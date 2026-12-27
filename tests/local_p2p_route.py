#!/usr/bin/env python3
"""Prove large local ROS payload uses peer TCP rather than the local Router."""
from __future__ import annotations

import argparse
import array
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import pwd
import shutil

import json5


ROOT = Path(__file__).resolve().parents[1]


def child(role, output):
    import rclpy
    from rclpy.node import Node
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from std_msgs.msg import UInt8MultiArray
    rclpy.init()
    node = Node("multipath_local_p2p_" + role, enable_rosout=False,
                start_parameter_services=False)
    qos = QoSProfile(depth=4, reliability=ReliabilityPolicy.RELIABLE)
    report = {"status": "FAIL", "role": role}
    try:
        if role == "receive":
            rows = []
            subscriber = node.create_subscription(UInt8MultiArray, "/p2p/large",
                lambda message: rows.append(len(message.data)), qos)
            end = time.monotonic() + 20
            while len(rows) < 40 and time.monotonic() < end:
                rclpy.spin_once(node, timeout_sec=.05)
            report.update(status="PASS" if len(rows) >= 40 else "FAIL",
                          samples=len(rows), payload_bytes=sum(rows))
        else:
            publisher = node.create_publisher(UInt8MultiArray, "/p2p/large", qos)
            end = time.monotonic() + 8
            while publisher.get_subscription_count() < 1 and time.monotonic() < end:
                rclpy.spin_once(node, timeout_sec=.05)
            if publisher.get_subscription_count() < 1:
                raise TimeoutError("local subscriber was not discovered")
            message = UInt8MultiArray()
            message.data = array.array("B", b"x" * (256 * 1024))
            for _ in range(50):
                publisher.publish(message)
                rclpy.spin_once(node, timeout_sec=.05)
            report.update(status="PASS", samples=50,
                          payload_bytes=50 * len(message.data))
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        output.write_text(json.dumps(report, indent=2) + "\n")
        node.destroy_node()
        rclpy.try_shutdown()
    return report["status"] != "PASS"


def pcap_tcp_payload(path):
    data = Path(path).read_bytes()
    endian = "<" if data[:4] == b"\xd4\xc3\xb2\xa1" else ">"
    linktype = struct.unpack_from(endian + "I", data, 20)[0]
    if linktype not in (1, 0):
        raise RuntimeError("unsupported pcap link type")
    offset = 24
    payload = packets = 0
    while offset + 16 <= len(data):
        _, _, length, _ = struct.unpack_from(endian + "IIII", data, offset)
        offset += 16
        frame = data[offset:offset + length]
        offset += length
        # tcpdump on Linux loopback writes Ethernet-compatible SLL in this
        # environment; locate the IPv4 header defensively.
        ip_offset = 14 if len(frame) >= 14 and frame[12:14] == b"\x08\x00" else 16
        if len(frame) < ip_offset + 40 or frame[ip_offset] >> 4 != 4:
            continue
        packet = frame[ip_offset:]
        if packet[9] != 6:
            continue
        ip_header = (packet[0] & 15) * 4
        tcp_header = (packet[ip_header + 12] >> 4) * 4
        size = max(0, struct.unpack_from("!H", packet, 2)[0] - ip_header - tcp_header)
        if size:
            payload += size
            packets += 1
    return {"packets": packets, "payload_bytes": payload}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--child", choices=["publish", "receive"])
    parser.add_argument("--output", type=Path)
    arguments = parser.parse_args()
    if arguments.child:
        return child(arguments.child, arguments.output)
    if os.geteuid() != 0:
        raise PermissionError("route capture requires root; ROS processes are demoted to the normal user")

    evidence = arguments.output or ROOT / "evidence/redesign-local-p2p-route-20261206"
    if evidence.exists():
        evidence.rename(evidence.with_name(evidence.name + "-previous-" + str(time.time_ns())))
    evidence.mkdir(parents=True)
    account = pwd.getpwnam("common")
    shutil.chown(evidence, user=account.pw_uid, group=account.pw_gid)
    report = {"status": "FAIL", "scope": __doc__.strip()}
    processes = []
    logs = []
    with tempfile.TemporaryDirectory(prefix="rmw-local-p2p-") as temporary:
        temporary = Path(temporary)
        source = json5.loads((ROOT / "tests/fixtures/minimal.json5").read_text())
        source["node"]["ros_domain_id"] = 191
        source["node"]["logical_domain"] = 191
        source["communication"]["rules"].append({
            "kind": "topic", "name": "/p2p/large",
            "type": "std_msgs/msg/UInt8MultiArray", "class": "reliable",
            "from": "control", "to": "robot"})
        config = temporary / "config.json5"
        config.write_text(json.dumps(source))
        temporary.chmod(0o755)
        shutil.chown(config, user=account.pw_uid, group=account.pw_gid)
        setup = subprocess.check_output(["/bin/bash", "-lc",
            "source /opt/ros/humble/setup.bash; "
            f"source {ROOT / 'install/setup.bash'}; env -0"])
        environment = {row.split(b"=", 1)[0].decode(): row.split(b"=", 1)[1].decode()
                       for row in setup.split(b"\0") if b"=" in row}
        environment.update(PYTHONPATH=str(ROOT / "control") + ":" + environment.get("PYTHONPATH", ""))
        rendered = subprocess.run([sys.executable, "-m", "multipath.launcher", "render",
            "--config", str(config), "--output", str(temporary / "generated")],
            env=environment, text=True, capture_output=True, check=True)
        manifest = json.loads(rendered.stdout)
        shutil.chown(temporary / "generated", user=account.pw_uid, group=account.pw_gid)
        for path in (temporary / "generated").rglob("*"):
            shutil.chown(path, user=account.pw_uid, group=account.pw_gid)
        environment.update(manifest["environment"])
        environment.pop("ZENOH_CONFIG_OVERRIDE", None)

        def spawn(name, argv, *, ordinary=True):
            log = (evidence / (name + ".log")).open("w")
            logs.append(log)
            command = (["runuser", "-u", account.pw_name, "--"] if ordinary else []) + argv
            process = subprocess.Popen(command, env=environment, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            processes.append(process)
            return process

        try:
            router = spawn("router", ["strace", "-f", "-yy", "-s", "0", "-o",
                str(evidence / "router.strace"), "-e",
                "trace=read,write,readv,writev,recvfrom,sendto,recvmsg,sendmsg",
                "runuser", "-u", account.pw_name, "--",
                str(ROOT / "install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core")],
                ordinary=False)
            environment["ZENOH_ROUTER_CONFIG_URI"] = manifest["files"]["router.json5"]
            capture = spawn("capture", ["tcpdump", "-n", "-U", "-i", "lo", "-s", "0",
                "-w", str(evidence / "loopback.pcap"), "tcp"], ordinary=False)
            time.sleep(2)
            receiver = spawn("receiver", [sys.executable, __file__, "--child", "receive",
                "--output", str(evidence / "receiver.json")])
            time.sleep(1)
            publisher = spawn("publisher", [sys.executable, __file__, "--child", "publish",
                "--output", str(evidence / "publisher.json")])
            publisher.wait(timeout=25)
            receiver.wait(timeout=25)
            capture.send_signal(signal.SIGINT)
            capture.wait(timeout=8)
            os.killpg(router.pid, signal.SIGINT)
            try:
                router.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(router.pid, signal.SIGKILL)
                router.wait(timeout=5)
            received = json.loads((evidence / "receiver.json").read_text())
            published = json.loads((evidence / "publisher.json").read_text())
            loopback = pcap_tcp_payload(evidence / "loopback.pcap")
            trace = (evidence / "router.strace").read_text(errors="replace")
            router_bytes = 0
            for line in trace.splitlines():
                match = re.search(r"\)\s+=\s+(\d+)\s*$", line)
                if match and any(call + "(" in line for call in
                                 ("read", "write", "readv", "writev", "recvfrom",
                                  "sendto", "recvmsg", "sendmsg")):
                    router_bytes += int(match.group(1))
            if received["status"] != "PASS" or published["status"] != "PASS":
                raise RuntimeError("local payload delivery failed")
            # TCP segmentation/offload can make a small fraction invisible to
            # a host pcap.  Require enough bytes to identify the payload path.
            if loopback["payload_bytes"] < received["payload_bytes"] * .9:
                raise RuntimeError("large payload was not observed on direct loopback TCP")
            # If the Router carried the 12.5 MiB payload, traced Router I/O
            # would exceed that size.  Discovery and graph traffic remains.
            if router_bytes >= received["payload_bytes"] // 2:
                raise RuntimeError("Router I/O is too large for a direct local peer path")
            report.update(status="PASS", published=published, received=received,
                loopback_tcp=loopback, router_traced_io_bytes=router_bytes,
                router_payload_ratio=router_bytes / published["payload_bytes"],
                router_processes=1, local_relay_processes=0)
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
            for log in logs:
                log.close()
    (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
