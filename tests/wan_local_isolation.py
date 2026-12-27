#!/usr/bin/env python3
"""Cut and restore a virtual WAN while local ROS peer traffic remains active.

The two Router/ROS stacks run in independent Linux network namespaces.  This
is a post-OMR virtual overlay test and does not claim a physical OMR result.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import json5


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "control"))
from multipath.config import peer_runtime, validate
from multipath.router import generate, router_id


def run(arguments, *, check=True):
    return subprocess.run(arguments, text=True, capture_output=True,
                          timeout=20, check=check)


def main():
    if os.geteuid() != 0:
        raise PermissionError("WAN-isolation test requires root for network namespaces")
    evidence = Path(sys.argv[1] if len(sys.argv) > 1 else
                    ROOT / "evidence/redesign-wan-local-isolation-20261206")
    if evidence.exists():
        evidence.rename(evidence.with_name(evidence.name + "-previous-" +
                                           str(time.time_ns())))
    evidence.mkdir(parents=True)
    account = pwd.getpwnam("common")
    shutil.chown(evidence, user=account.pw_uid, group=account.pw_gid)
    token = str(os.getpid())[-5:]
    namespaces = {"control": "wi-c" + token, "robot": "wi-r" + token}
    processes = []
    streams = []
    report = {"status": "FAIL", "scope": __doc__.strip()}

    with tempfile.TemporaryDirectory(prefix="rmw-wan-isolation-") as temporary:
        temporary = Path(temporary)
        source = json5.loads((ROOT / "tests/fixtures/minimal.json5").read_text())
        source["node"].update(ros_domain_id=196, logical_domain=196)
        source["peers"][0]["transports"] = ["mpquic"]
        source["omr"]["transports"]["mptcp"]["enabled"] = False
        control = validate(source)
        robot = json.loads(json.dumps(source))
        robot["node"].update(id="robot", role="router",
                             router_id=router_id({"id": "robot"}))
        robot["peers"] = [{"id": "control", "zenoh_id": router_id({"id": "control"}),
                            "transports": ["mpquic"], "interfaces": "auto"}]
        robot["omr"]["role"] = "router"
        robot = validate(robot)
        configurations = {"control": control, "robot": robot}
        manifests = {}

        def spawn(namespace, name, command):
            stream = (evidence / (name + ".log")).open("wb")
            streams.append(stream)
            process = subprocess.Popen(
                ["ip", "netns", "exec", namespaces[namespace], "runuser", "-u",
                 account.pw_name, "--", "/bin/bash", "-lc", command],
                stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
            processes.append(process)
            return process

        def ros(namespace, name, arguments):
            exports = " ".join(
                f"export {key}={json.dumps(value)};"
                for key, value in manifests[namespace]["environment"].items())
            return spawn(namespace, name,
                "source /opt/ros/humble/setup.bash; "
                f"source {ROOT / 'install/setup.bash'}; {exports} exec {arguments}")

        try:
            for namespace in namespaces.values():
                run(["ip", "netns", "add", namespace])
                run(["ip", "-n", namespace, "link", "set", "lo", "up"])
            link = peer_runtime(control, "robot", "mpquic")
            left, right = "wic" + token, "wir" + token
            run(["ip", "link", "add", left, "type", "veth", "peer", "name", right])
            run(["ip", "link", "set", left, "netns", namespaces["control"]])
            run(["ip", "link", "set", right, "netns", namespaces["robot"]])
            interface = link["interface"]
            for namespace, old_name, configuration, peer in (
                    ("control", left, control, "robot"),
                    ("robot", right, robot, "control")):
                local = peer_runtime(configuration, peer, "mpquic")["local_address"]
                run(["ip", "-n", namespaces[namespace], "link", "set", old_name,
                     "name", interface])
                run(["ip", "-n", namespaces[namespace], "address", "add",
                     local + "/29", "dev", interface])
                run(["ip", "-n", namespaces[namespace], "link", "set", interface, "up"])

            for name, configuration in configurations.items():
                manifests[name] = generate(configuration, temporary / name)
            shutil.chown(temporary, user=account.pw_uid, group=account.pw_gid)
            for path in temporary.rglob("*"):
                shutil.chown(path, user=account.pw_uid, group=account.pw_gid)

            routers = {}
            for name in namespaces:
                routers[name] = spawn(name, name + "-router",
                    "source /opt/ros/humble/setup.bash; "
                    f"source {ROOT / 'install/setup.bash'}; "
                    f"export ZENOH_ROUTER_CONFIG_URI={manifests[name]['files']['router.json5']}; "
                    f"exec {ROOT / 'install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core'}")
            time.sleep(3)
            if any(process.poll() is not None for process in routers.values()):
                raise RuntimeError("a Router exited during startup")
            router_pids = {name: process.pid for name, process in routers.items()}

            helper = ROOT / "tests/outage_topic_peer.py"
            publishers = [
                ros("control", "local-publisher",
                    f"python3 {helper} publish --topic /local/heartbeat --duration 32"),
                ros("robot", "wan-publisher",
                    f"python3 {helper} publish --topic /demo/chatter --duration 32"),
            ]
            continuous_output = evidence / "local-continuous.json"
            continuous = ros("control", "local-continuous",
                f"python3 {helper} probe --topic /local/heartbeat --duration 25 "
                f"--minimum 250 --output {continuous_output}")
            time.sleep(2)

            before_output = evidence / "wan-before.json"
            before = ros("control", "wan-before",
                f"python3 {helper} probe --topic /demo/chatter --duration 4 "
                f"--minimum 20 --output {before_output}")
            if before.wait(timeout=12):
                raise RuntimeError("WAN communication was not established before the fault")

            outage_started = time.time()
            for namespace in namespaces.values():
                run(["ip", "-n", namespace, "link", "set", interface, "down"])
            time.sleep(2)
            during_output = evidence / "local-new-during-outage.json"
            during = ros("control", "local-new-during-outage",
                f"python3 {helper} probe --topic /local/heartbeat --duration 5 "
                f"--minimum 50 --output {during_output}")
            if during.wait(timeout=12):
                raise RuntimeError("new local node failed during WAN outage")
            outage_restored = time.time()
            for namespace in namespaces.values():
                run(["ip", "-n", namespace, "link", "set", interface, "up"])
            time.sleep(3)
            after_output = evidence / "wan-after.json"
            after = ros("control", "wan-after",
                f"python3 {helper} probe --topic /demo/chatter --duration 6 "
                f"--minimum 20 --output {after_output}")
            if after.wait(timeout=15):
                raise RuntimeError("WAN communication did not recover")
            if continuous.wait(timeout=12):
                raise RuntimeError("existing local subscriber did not survive WAN outage")
            for process in publishers:
                process.wait(timeout=15)

            continuous_data = json.loads(continuous_output.read_text())
            during_data = json.loads(during_output.read_text())
            before_data = json.loads(before_output.read_text())
            after_data = json.loads(after_output.read_text())
            during_existing = sum(outage_started <= value <= outage_restored
                                  for value in continuous_data["arrivals"])
            if during_existing < 50:
                raise RuntimeError("existing local stream did not continue during WAN outage")
            if any(process.poll() is not None for process in routers.values()):
                raise RuntimeError("Router identity was not preserved")
            report.update(status="PASS", virtual_post_omr_overlay=True,
                router_pids=router_pids, router_identity_preserved=True,
                local_relay_processes=0, existing_local=continuous_data,
                existing_local_samples_during_outage=during_existing,
                new_local_node_during_outage=during_data,
                wan_before=before_data, wan_after=after_data,
                outage_seconds=outage_restored - outage_started)
        except Exception as error:
            report["error"] = type(error).__name__ + ": " + str(error)
        finally:
            for process in reversed(processes):
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                        process.wait(timeout=5)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
            for stream in streams:
                stream.close()
            for namespace in namespaces.values():
                subprocess.run(["ip", "netns", "delete", namespace],
                               capture_output=True)
    (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
