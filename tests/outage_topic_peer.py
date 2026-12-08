#!/usr/bin/env python3
"""Small ROS publisher/probe used by the WAN-isolation integration test."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("publish", "probe"))
    parser.add_argument("--topic", required=True)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--minimum", type=int, default=1)
    arguments = parser.parse_args()
    qos = QoSProfile(depth=16, reliability=ReliabilityPolicy.BEST_EFFORT)
    rclpy.init()
    node = Node("multipath_outage_" + arguments.role + "_" +
                arguments.topic.strip("/").replace("/", "_"),
                enable_rosout=False, start_parameter_services=False)
    started = time.time()
    report = {"status": "FAIL", "topic": arguments.topic,
              "started_unix": started, "arrivals": []}
    try:
        if arguments.role == "publish":
            publisher = node.create_publisher(String, arguments.topic, qos)
            sequence = 0
            deadline = time.monotonic() + arguments.duration
            while time.monotonic() < deadline:
                publisher.publish(String(data=str(sequence)))
                sequence += 1
                rclpy.spin_once(node, timeout_sec=.05)
            report.update(status="PASS", samples=sequence)
        else:
            node.create_subscription(String, arguments.topic,
                lambda _message: report["arrivals"].append(time.time()), qos)
            deadline = time.monotonic() + arguments.duration
            while time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=.05)
            arrivals = report["arrivals"]
            report.update(status="PASS" if len(arrivals) >= arguments.minimum else "FAIL",
                          samples=len(arrivals),
                          maximum_interarrival_seconds=max(
                              (right - left for left, right in zip(arrivals, arrivals[1:])),
                              default=None))
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        report["finished_unix"] = time.time()
        if arguments.output:
            arguments.output.write_text(json.dumps(report, indent=2) + "\n")
        node.destroy_node()
        rclpy.try_shutdown()
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
