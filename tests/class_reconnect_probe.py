#!/usr/bin/env python3
"""Inject native class recovery and prove the peer transport stays alive."""
import argparse
import json
from pathlib import Path
import socket
import struct
import subprocess
import time


def exact(connection, length):
    result = b""
    while len(result) < length:
        chunk = connection.recv(length - len(result))
        if not chunk:
            raise EOFError("router control socket closed")
        result += chunk
    return result


def inventory(path):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(path)
        connection.sendall(bytes([255]))
        length = struct.unpack("!I", exact(connection, 4))[0]
        return json.loads(exact(connection, length))


def port_matches(link, port):
    suffix = f":{port}"
    return any(item.split("?", 1)[0].endswith(suffix)
               for item in (link["source"], link["destination"]))


def pid(service):
    return int(subprocess.check_output(
        ["systemctl", "--user", "show", "-p", "MainPID", "--value", service],
        text=True).strip())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--service", default="rmw-multipath-router.service")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    before = inventory(args.socket)
    before_pid = pid(args.service)
    started = time.time()
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(args.socket)
        connection.sendall(bytes([254]) + args.port.to_bytes(2, "big"))
        scheduled = struct.unpack("!i", exact(connection, 4))[0]
    samples = []
    stable_since = None
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        links = inventory(args.socket)
        target = [link for link in links if port_matches(link, args.port)]
        other = [link for link in links if not port_matches(link, args.port)
                 and link["source"].split("/", 1)[0] in ("tcp", "udp")]
        protocols = sorted({link["source"].split("/", 1)[0] for link in target})
        samples.append({"time": time.time(), "target_count": len(target),
                        "target_protocols": protocols, "other_count": len(other)})
        if set(protocols) == {"tcp", "udp"} and len(samples) > 2:
            stable_since = stable_since or time.monotonic()
            if time.monotonic() - stable_since >= 2.0:
                break
        else:
            stable_since = None
        time.sleep(0.05)
    final = inventory(args.socket)
    after_pid = pid(args.service)
    initial_target = [link for link in before if port_matches(link, args.port)]
    final_target = [link for link in final if port_matches(link, args.port)]
    longest_absence = 0.0
    longest_all_absence = 0.0
    absence_started = None
    all_absence_started = None
    for sample in samples:
        if sample["target_count"] == 0:
            absence_started = absence_started or sample["time"]
        elif absence_started is not None:
            longest_absence = max(longest_absence, sample["time"] - absence_started)
            absence_started = None
        if sample["target_count"] + sample["other_count"] == 0:
            all_absence_started = all_absence_started or sample["time"]
        elif all_absence_started is not None:
            longest_all_absence = max(longest_all_absence, sample["time"] - all_absence_started)
            all_absence_started = None
    if absence_started is not None:
        longest_absence = max(longest_absence, time.time() - absence_started)
    if all_absence_started is not None:
        longest_all_absence = max(longest_all_absence, time.time() - all_absence_started)
    report = {
        "status": "FAIL",
        "port": args.port,
        "scheduled": scheduled,
        "started_at": started,
        "finished_at": time.time(),
        "router_pid_before": before_pid,
        "router_pid_after": after_pid,
        "router_process_preserved": before_pid == after_pid,
        "initial_target_protocols": sorted({x["source"].split("/", 1)[0] for x in initial_target}),
        "final_target_protocols": sorted({x["source"].split("/", 1)[0] for x in final_target}),
        "minimum_target_links": min((x["target_count"] for x in samples), default=0),
        "minimum_other_links": min((x["other_count"] for x in samples), default=0),
        "maximum_target_absence_seconds": longest_absence,
        "maximum_all_link_absence_seconds": longest_all_absence,
        "samples": samples,
    }
    report["status"] = "PASS" if all((
        scheduled == len(initial_target) == 2,
        report["router_process_preserved"],
        report["initial_target_protocols"] == ["tcp", "udp"],
        report["final_target_protocols"] == ["tcp", "udp"],
        report["maximum_target_absence_seconds"] <= 0.5,
        report["maximum_all_link_absence_seconds"] <= 0.5,
    )) else "FAIL"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "samples"}, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
