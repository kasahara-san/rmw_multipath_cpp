#!/usr/bin/env python3
"""Publish or verify a bounded payload on one configured ROS class topic."""
import argparse
import json
from pathlib import Path
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import String


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("publish", "subscribe"))
    parser.add_argument("--topic", required=True)
    parser.add_argument("--reliability", choices=("reliable", "best_effort"), required=True)
    parser.add_argument("--durability", choices=("volatile", "transient_local"), default="volatile")
    parser.add_argument("--payload-bytes", type=int, default=65536)
    parser.add_argument("--rate", type=float, default=5.0)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--minimum", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    if not 1024 <= arguments.payload_bytes <= 1024 * 1024:
        raise ValueError("payload-bytes must be 1024..1048576")
    if not .1 <= arguments.rate <= 100:
        raise ValueError("rate must be 0.1..100 Hz")

    qos = QoSProfile(
        depth=8,
        reliability=(ReliabilityPolicy.RELIABLE if arguments.reliability == "reliable"
                     else ReliabilityPolicy.BEST_EFFORT),
        durability=(DurabilityPolicy.TRANSIENT_LOCAL if arguments.durability == "transient_local"
                    else DurabilityPolicy.VOLATILE),
    )
    rclpy.init()
    node = Node("multipath_class_payload_" + arguments.role, enable_rosout=False,
                start_parameter_services=False)
    report = {"status": "FAIL", "role": arguments.role, "topic": arguments.topic,
              "reliability": arguments.reliability, "durability": arguments.durability,
              "payload_bytes": arguments.payload_bytes, "messages": 0, "bytes": 0}
    prefix = "rmw-multipath-class-payload:"
    body = "P" * arguments.payload_bytes
    try:
        deadline = time.monotonic() + arguments.duration
        if arguments.role == "publish":
            publisher = node.create_publisher(String, arguments.topic, qos)
            sequence = 0
            period = 1.0 / arguments.rate
            next_send = time.monotonic()
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_send:
                    publisher.publish(String(data=prefix + str(sequence) + ":" + body))
                    sequence += 1
                    next_send += period
                rclpy.spin_once(node, timeout_sec=min(.02, max(0.0, next_send-time.monotonic())))
            report.update(status="PASS" if sequence >= arguments.minimum else "FAIL",
                          messages=sequence, bytes=sequence * arguments.payload_bytes)
        else:
            def receive(message):
                if not message.data.startswith(prefix):
                    return
                _, payload = message.data.rsplit(":", 1)
                if payload != body:
                    raise AssertionError("payload corruption")
                report["messages"] += 1
                report["bytes"] += len(payload)
            node.create_subscription(String, arguments.topic, receive, qos)
            while time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=.05)
            report["status"] = "PASS" if report["messages"] >= arguments.minimum else "FAIL"
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        report["finished_unix"] = time.time()
        arguments.output.parent.mkdir(parents=True, exist_ok=True)
        arguments.output.write_text(json.dumps(report, indent=2) + "\n")
        node.destroy_node()
        rclpy.try_shutdown()
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
