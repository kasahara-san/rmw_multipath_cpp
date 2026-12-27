#!/usr/bin/env python3
"""One control and two independent robot network namespaces using v3 Routers.

This validates multi-peer routing and isolation without claiming physical OMR
coverage.  The namespaces have separate network stacks and one overlay link per
robot, so local Zenoh peer listeners cannot bypass the Router boundary.
"""
import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "control"))
from multipath.config import load, peer_runtime
from multipath.router import generate


def run(arguments, **kwargs):
    return subprocess.run(arguments, text=True, check=True, **kwargs)


def main():
    if os.geteuid() != 0:
        raise PermissionError("multi-robot namespace test requires root")
    evidence = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "evidence/multi-robot-v3")
    evidence.mkdir(parents=True, exist_ok=True)
    user = pwd.getpwnam("common")
    shutil.chown(evidence, user="common", group="common")
    token = str(os.getpid())[-5:]
    namespaces = {"control": "mc" + token, "robot-a": "ma" + token, "robot-b": "mb" + token}
    runtime = Path("/tmp") / ("rmw-multi-" + token)
    processes = []
    report = {"status": "FAIL", "scope": "three independent Linux network namespaces; virtual overlay links; no physical OMR claim"}

    configurations = {
        "control": ROOT / "tests/fixtures/multi-robot-control.json5",
        "robot-a": ROOT / "tests/fixtures/multi-robot-a.json5",
        "robot-b": ROOT / "tests/fixtures/multi-robot-b.json5",
    }
    data = {name: load(path) for name, path in configurations.items()}
    manifests = {}

    def command(name, command_text, log_name):
        log = (evidence / log_name).open("wb")
        process = subprocess.Popen([
            "ip", "netns", "exec", namespaces[name], "runuser", "-u", "common", "--",
            "/bin/bash", "-lc", command_text,
        ], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((process, log))
        return process

    def router(name):
        manifest = manifests[name]
        return command(name,
            "source /opt/ros/humble/setup.bash; "
            f"source {ROOT}/install/setup.bash; "
            f"export ZENOH_ROUTER_CONFIG_URI={manifest['files']['router.json5']}; "
            f"exec {ROOT}/install/rmw_multipath_cpp/lib/"
            "rmw_multipath_cpp/rmw_zenohd_core",
            name + "-router.log")

    def ros(name, arguments, log_name):
        exports = " ".join(f"export {key}={json.dumps(value)};" for key, value in manifests[name]["environment"].items())
        return command(name,
            "source /opt/ros/humble/setup.bash; "
            f"source {ROOT}/install/setup.bash; " + exports + " exec " + arguments,
            log_name)

    try:
        for namespace in namespaces.values():
            run(["ip", "netns", "add", namespace])
            run(["ip", "-n", namespace, "link", "set", "lo", "up"])

        control = data["control"]
        for index, robot in enumerate(("robot-a", "robot-b"), 1):
            left, right = "cl" + token[-3:] + str(index), "rb" + token[-3:] + str(index)
            run(["ip", "link", "add", left, "type", "veth", "peer", "name", right])
            run(["ip", "link", "set", left, "netns", namespaces["control"]])
            run(["ip", "link", "set", right, "netns", namespaces[robot]])
            server_link = peer_runtime(control, robot, "mpquic")
            robot_link = peer_runtime(data[robot], "control", "mpquic")
            assert server_link["subnet"] == robot_link["subnet"]
            interface = server_link["interface"]
            run(["ip", "-n", namespaces["control"], "link", "set", left, "name", interface])
            run(["ip", "-n", namespaces[robot], "link", "set", right, "name", interface])
            for node, address in (("control", server_link["local_address"]), (robot, robot_link["local_address"])):
                run(["ip", "-n", namespaces[node], "address", "add", address + "/29", "dev", interface])
                run(["ip", "-n", namespaces[node], "link", "set", interface, "up"])

        for name, value in data.items():
            directory = runtime / name
            manifests[name] = generate(value, directory)
        shutil.chown(runtime, user="common", group="common")
        for path in runtime.rglob("*"):
            shutil.chown(path, user="common", group="common")

        requested_order = os.environ.get("RMW_MULTIPATH_ROUTER_ORDER", "control-first")
        if requested_order == "control-first":
            router_order = ("control", "robot-a", "robot-b")
        elif requested_order == "robots-first":
            router_order = ("robot-a", "robot-b", "control")
        else:
            raise ValueError("RMW_MULTIPATH_ROUTER_ORDER must be control-first or robots-first")
        routers = {}
        for name in router_order:
            routers[name] = router(name)
            time.sleep(1)
        time.sleep(3)
        if any(process.poll() is not None for process in routers.values()):
            raise RuntimeError("a Zenoh Router exited during startup")

        servers = {}
        for robot in ("robot-a", "robot-b"):
            output = evidence / (robot + "-server.json")
            servers[robot] = ros(robot,
                f"python3 {ROOT / 'tests/multi_robot_peer.py'} server --robot {robot} --output {output}",
                robot + "-server.log")
        for _ in range(150):
            if all((evidence / (robot + "-server.json")).exists() for robot in servers):
                break
            time.sleep(0.1)
        if not all((evidence / (robot + "-server.json")).exists() for robot in servers):
            raise RuntimeError("robot servers did not become ready")

        first = evidence / "both-initial.json"
        client = ros("control", f"python3 {ROOT / 'tests/multi_robot_peer.py'} client --output {first}", "both-initial.log")
        if client.wait(timeout=60) or json.loads(first.read_text())["status"] != "PASS":
            raise RuntimeError("initial two-robot communication failed")

        # Remove one independent robot PC.  The other robot must remain usable.
        servers["robot-a"].terminate(); routers["robot-a"].terminate()
        servers["robot-a"].wait(timeout=10); routers["robot-a"].wait(timeout=10)
        second = evidence / "robot-b-during-a-outage.json"
        client = ros("control",
            f"python3 {ROOT / 'tests/multi_robot_peer.py'} client --robots robot-b --output {second}",
            "robot-b-during-a-outage.log")
        if client.wait(timeout=60) or json.loads(second.read_text())["status"] != "PASS":
            raise RuntimeError("robot-b was affected by robot-a outage")

        # Re-add robot A as an independently restarted PC and revalidate both.
        routers["robot-a"] = router("robot-a")
        time.sleep(2)
        servers["robot-a"] = ros("robot-a",
            f"python3 {ROOT / 'tests/multi_robot_peer.py'} server --robot robot-a --output {evidence / 'robot-a-readded-server.json'}",
            "robot-a-readded-server.log")
        time.sleep(3)
        third = evidence / "both-after-readd.json"
        client = ros("control", f"python3 {ROOT / 'tests/multi_robot_peer.py'} client --output {third}", "both-after-readd.log")
        if client.wait(timeout=60) or json.loads(third.read_text())["status"] != "PASS":
            raise RuntimeError("two-robot communication did not recover after re-add")

        report.update(status="PASS", peer_ids={name: manifests[name]["router_id"] for name in manifests},
            router_start_order=list(router_order),
            one_router_per_pc=True, local_relays=0,
            initial=json.loads(first.read_text()),
            unaffected_peer=json.loads(second.read_text()),
            after_readd=json.loads(third.read_text()))
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        for process, stream in reversed(processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try: os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
            stream.close()
        for namespace in namespaces.values():
            subprocess.run(["ip", "netns", "delete", namespace], capture_output=True)
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
