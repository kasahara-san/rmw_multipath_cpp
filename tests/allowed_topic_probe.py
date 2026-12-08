#!/usr/bin/env python3
"""Non-moving end-to-end probe over an allowed robot-to-control Topic."""
import argparse
import json
from pathlib import Path
import time

import rclpy
from rcl_interfaces.msg import ParameterEvent
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("publisher", "subscriber"))
    parser.add_argument("--marker", required=True)
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    rclpy.init()
    node = Node("multipath_allowed_topic_" + args.role,
                enable_rosout=False, start_parameter_services=False)
    qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE)
    report = {"status": "FAIL", "role": args.role, "marker": args.marker,
              "messages": 0, "started_at": time.time()}
    deadline = time.monotonic() + args.seconds
    try:
        if args.role == "publisher":
            publisher = node.create_publisher(ParameterEvent, "/parameter_events", qos)
            sequence = 0
            while rclpy.ok() and time.monotonic() < deadline:
                message = ParameterEvent()
                message.node = args.marker + ":" + str(sequence)
                publisher.publish(message)
                sequence += 1
                report["messages"] = sequence
                rclpy.spin_once(node, timeout_sec=0.1)
            report["status"] = "PASS" if sequence else "FAIL"
        else:
            received = []
            def callback(message):
                if message.node.startswith(args.marker + ":"):
                    received.append(message.node)
            subscription = node.create_subscription(
                ParameterEvent, "/parameter_events", callback, qos)
            while rclpy.ok() and time.monotonic() < deadline and len(received) < 5:
                rclpy.spin_once(node, timeout_sec=0.1)
            report["messages"] = len(received)
            report["samples"] = received[:5]
            report["status"] = "PASS" if len(received) >= 5 else "FAIL"
            node.destroy_subscription(subscription)
    finally:
        report["finished_at"] = time.time()
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2), flush=True)
        node.destroy_node()
        rclpy.shutdown()
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
