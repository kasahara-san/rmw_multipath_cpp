#!/usr/bin/env python3
"""Measure v3 Router priority ON/OFF over one saturated virtual WAN.

This exercises the current JSON5-derived Router configuration and real ROS 2
Topic/Action traffic.  The veth is the post-OMR overlay, so this test proves
Zenoh class separation and Linux queuing without claiming a physical OMR run.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "control"))
from multipath.config import peer_runtime, validate
from multipath.router import generate, router_id


def run(argv, *, check=True, **kwargs):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=20, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f"{argv}: {result.stderr or result.stdout}")
    return result


def pcap_dscp_payload(path):
    """Return captured IP payload bytes by protocol and DSCP."""
    data = Path(path).read_bytes()
    endian = "<" if data[:4] == b"\xd4\xc3\xb2\xa1" else ">"
    offset = 24
    result = {}
    while offset + 16 <= len(data):
        _, _, length, _ = struct.unpack_from(endian + "IIII", data, offset)
        offset += 16
        frame = data[offset:offset + length]
        offset += length
        if len(frame) < 34 or frame[12:14] != b"\x08\x00":
            continue
        packet = frame[14:]
        protocol = packet[9]
        if protocol not in (6, 17):
            continue
        header = (packet[0] & 15) * 4
        transport = 8 if protocol == 17 else (packet[header + 12] >> 4) * 4
        payload = max(0, struct.unpack_from("!H", packet, 2)[0] - header - transport)
        key = ("tcp" if protocol == 6 else "udp") + ":dscp:" + str(packet[1] >> 2)
        result[key] = result.get(key, 0) + payload
    return result


def source(node_id, role, peer_id, peer_zid):
    rules = []
    for owner, other in (("a", "b"), ("b", "a")):
        rules.extend([
            {"kind": "action", "name": f"/bench/{owner}/action",
             "type": "example_interfaces/action/Fibonacci", "class": "command",
             "from": other, "to": owner},
            {"kind": "topic", "name": f"/bench/{owner}/high",
             "type": "std_msgs/msg/Float64", "class": "state",
             "from": owner, "to": other},
            {"kind": "topic", "name": f"/bench/{owner}/bulk",
             "type": "std_msgs/msg/String", "class": "bulk",
             "from": owner, "to": other},
        ])
    return {
        "schema_version": 3,
        "node": {"id": node_id, "role": role, "ros_domain_id": 195,
                 "logical_domain": 986},
        "peers": [{"id": peer_id, "zenoh_id": peer_zid,
                   "addresses": ["192.0.2.2"],
                   "transports": ["mpquic"], "overlay_slot": 91}],
        "omr": {"role": role, "interfaces": ["v3qos0"],
                "management_interfaces": [], "discovery": "static",
                "transports": {"mpquic": {"enabled": True,
                    "scheduler": "wlb", "congestion_control": "bbr2"},
                    "mptcp": {"enabled": False}}},
        "communication": {"classes": {
            "command": {"priority": 1, "reliability": "reliable",
                        "transport": "mpquic", "queue_size": 8},
            "state": {"priority": 2, "reliability": "best_effort",
                      "transport": "mpquic", "queue_size": 2},
            "bulk": {"priority": 7, "reliability": "best_effort",
                     "transport": "mpquic", "queue_size": 1},
        }, "rules": rules},
    }


def main():
    if os.geteuid():
        raise PermissionError("v3 QoS namespace test requires root")
    output = Path(sys.argv[1] if len(sys.argv) > 1 else
                  ROOT / "evidence/redesign-v3-qos-live-20261206")
    if output.exists():
        output.rename(output.with_name(output.name + "-previous-" + str(time.time_ns())))
    output.mkdir(parents=True)
    account = pwd.getpwnam("common")
    shutil.chown(output, user=account.pw_uid, group=account.pw_gid)
    token = str(os.getpid())[-5:]
    namespaces = ["v3qa" + token, "v3qb" + token]
    runtime = Path("/tmp/v3-qos-" + token)
    processes = []
    streams = []
    report = {"status": "FAIL", "scope": __doc__.strip(), "cases": {}}
    setup = subprocess.check_output(["/bin/bash", "-lc",
        "source /opt/ros/humble/setup.bash; "
        f"source {ROOT / 'install/setup.bash'}; env -0"])
    ros_environment = {row.split(b"=", 1)[0].decode(): row.split(b"=", 1)[1].decode()
                       for row in setup.split(b"\0") if b"=" in row}

    def ns(index, *argv, **kwargs):
        return run(["ip", "netns", "exec", namespaces[index], *argv], **kwargs)

    def spawn(index, name, argv, env, directory, ordinary=True):
        stream = (directory / (name + ".log")).open("w")
        streams.append(stream)
        command = ["ip", "netns", "exec", namespaces[index]]
        if ordinary:
            command += ["runuser", "-u", account.pw_name, "--"]
        process = subprocess.Popen(command + argv, env=env, stdout=stream,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        processes.append(process)
        return process

    def stop_case():
        while processes:
            process = processes.pop()
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=8)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        while streams:
            streams.pop().close()

    try:
        for namespace in namespaces:
            run(["ip", "netns", "add", namespace])
            run(["ip", "-n", namespace, "link", "set", "lo", "up"])

        a_id, b_id = "a", "b"
        a_zid, b_zid = router_id({"id": a_id}), router_id({"id": b_id})
        configs = [validate(source(a_id, "server", b_id, b_zid)),
                   validate(source(b_id, "router", a_id, a_zid))]
        link_a = peer_runtime(configs[0], b_id, "mpquic")
        link_b = peer_runtime(configs[1], a_id, "mpquic")
        if link_a["subnet"] != link_b["subnet"] or link_a["interface"] != link_b["interface"]:
            raise RuntimeError("pair-derived overlay mismatch")
        interface = link_a["interface"]
        left, right = "vqa" + token[-4:], "vqb" + token[-4:]
        run(["ip", "link", "add", left, "type", "veth", "peer", "name", right])
        for index, device in enumerate((left, right)):
            run(["ip", "link", "set", device, "netns", namespaces[index]])
            run(["ip", "-n", namespaces[index], "link", "set", device, "name", interface])
            address = link_a["local_address"] if index == 0 else link_b["local_address"]
            run(["ip", "-n", namespaces[index], "address", "add", address + "/29",
                 "dev", interface])
            run(["ip", "-n", namespaces[index], "link", "set", interface, "up"])

        manifests = []
        for index, config in enumerate(configs):
            manifests.append(generate(config, runtime / str(index)))
        shutil.chown(runtime, user=account.pw_uid, group=account.pw_gid)
        for path in runtime.rglob("*"):
            shutil.chown(path, user=account.pw_uid, group=account.pw_gid)

        for enabled in (False, True):
            label = "on" if enabled else "off"
            directory = output / label
            directory.mkdir()
            shutil.chown(directory, user=account.pw_uid, group=account.pw_gid)
            for index in range(2):
                ns(index, "tc", "qdisc", "replace", "dev", interface, "root", "cake",
                   "bandwidth", "5mbit", "diffserv4" if enabled else "besteffort")

            for index in range(2):
                environment = dict(ros_environment, **manifests[index]["environment"])
                environment.pop("ZENOH_CONFIG_OVERRIDE", None)
                spawn(index, f"router-{index}", [
                    str(ROOT / "install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core")
                ], dict(environment,
                        ZENOH_ROUTER_CONFIG_URI=manifests[index]["files"]["router.json5"]),
                    directory)
            time.sleep(3)
            if any(process.poll() is not None for process in processes):
                raise RuntimeError(f"Router exited in QoS {label} case")
            capture = spawn(0, "capture", ["tcpdump", "-n", "-U", "-i", interface,
                "-s", "128", "-w", str(directory / "classes.pcap"), "tcp or udp"],
                os.environ.copy(), directory, ordinary=False)

            applications = []
            for index, site in enumerate(("a", "b")):
                environment = dict(ros_environment, **manifests[index]["environment"])
                environment.pop("ZENOH_CONFIG_OVERRIDE", None)
                applications.append(spawn(index, "app-" + site, [sys.executable,
                    str(ROOT / "tests/qos_peer.py"), "--site", site, "--output",
                    str(directory / (site + "-results.json")), "--bulk-best-effort"],
                    environment, directory))
            for process in applications:
                process.wait(timeout=100)
            if capture.poll() is None:
                capture.send_signal(signal.SIGINT)
                capture.wait(timeout=8)
            results = {site: json.loads((directory / (site + "-results.json")).read_text())
                       for site in ("a", "b")}
            tc = {}
            for index in range(2):
                tc[str(index)] = json.loads(ns(index, "tc", "-s", "-j", "qdisc", "show",
                                               "dev", interface).stdout)
            (directory / "tc.json").write_text(json.dumps(tc, indent=2) + "\n")
            report["cases"][label] = {"robots": results,
                "outer_dscp_payload_bytes": pcap_dscp_payload(directory / "classes.pcap")}
            if not all(row["status"] == "PASS" for row in results.values()):
                raise RuntimeError(f"QoS {label} ROS case failed")
            stop_case()

        def values(case, key):
            return [trial[key] for row in report["cases"][case]["robots"].values()
                    for trial in row["trials"] if trial["status"] == "PASS"]
        def summary(case, key):
            samples = sorted(values(case, key))
            return {"count": len(samples), "median": statistics.median(samples),
                    "p95": samples[int(.95 * (len(samples) - 1))], "maximum": max(samples),
                    "mean": statistics.mean(samples)}
        report["comparison"] = {
            "goal_accept_ms": {case: summary(case, "goal_accept_ms") for case in ("off", "on")},
            "cancel_reply_ms": {case: summary(case, "cancel_reply_ms") for case in ("off", "on")},
            "result_reply_ms": {case: summary(case, "result_reply_ms") for case in ("off", "on")},
            "statement": "PASS means both modes delivered all Actions; improvement is not assumed.",
        }
        report["status"] = "PASS"
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        stop_case()
        for namespace in namespaces:
            run(["ip", "netns", "delete", namespace], check=False)
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        shutil.chown(output / "report.json", user=account.pw_uid, group=account.pw_gid)
        shutil.rmtree(runtime, ignore_errors=True)
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
