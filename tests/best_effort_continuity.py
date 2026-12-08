#!/usr/bin/env python3
"""Measure a Best Effort ROS topic while link recovery is injected."""
import argparse
import json
import os
from pathlib import Path
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=18.0)
    parser.add_argument("--maximum-gap", type=float, default=2.0,
                        help="largest accepted inter-arrival gap in seconds")
    parser.add_argument("--fault-report", type=Path,
                        help="physical fault report used to exclude intentional all-path absence")
    parser.add_argument("--maximum-recovery-overhead", type=float, default=30.0,
                        help="accepted gap beyond the measured intentional all-path absence")
    parser.add_argument("--maximum-single-path-gap", type=float, default=10.0,
                        help="accepted interruption while one physical path remains")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ready", type=Path,
                        help="touch after ten samples so an external fault injector can synchronize")
    args = parser.parse_args()
    if args.ready:
        args.ready.unlink(missing_ok=True)
    rclpy.init()
    node = Node("multipath_best_effort_continuity", enable_rosout=False,
                start_parameter_services=False)
    arrivals = []
    def receive(_):
        arrivals.append(time.time())
        if args.ready and len(arrivals) == 10:
            args.ready.parent.mkdir(parents=True, exist_ok=True)
            args.ready.write_text(str(arrivals[-1]) + "\n")
    node.create_subscription(
        String, "/multipath_test/best_effort",
        receive,
        QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT))
    started = time.time()
    while time.time() - started < args.duration:
        rclpy.spin_once(node, timeout_sec=0.05)
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    finished = time.time()
    startup_delay = arrivals[0] - started if arrivals else None
    tail_gap = finished - arrivals[-1] if arrivals else None
    measured_outage = 0.0
    fault_trials = []
    if args.fault_report:
        fault = json.loads(args.fault_report.read_text())
        fault_trials = fault.get("trials", [])
        measured_outage = max((
            trial["recovered_at"] - trial["absence_observed_at"]
            for trial in fault_trials
            if len(trial.get("detached", [])) > 1
        ), default=0.0)
    maximum_allowed_gap = max(
        args.maximum_gap,
        measured_outage + args.maximum_recovery_overhead if args.fault_report else 0.0,
    )
    gap_rows = [(b - a, a, b) for a, b in zip(arrivals, arrivals[1:])]
    single_path_gaps = []
    unrelated_gaps = []
    for gap, before, after in gap_rows:
        overlapping = [trial for trial in fault_trials
                       if before <= trial["recovered_at"] + args.maximum_single_path_gap
                       and after >= trial["started_at"]]
        if any(len(trial.get("detached", [])) > 1 for trial in overlapping):
            continue
        if any(len(trial.get("detached", [])) == 1 for trial in overlapping):
            single_path_gaps.append(gap)
        elif not overlapping:
            unrelated_gaps.append(gap)
    maximum_single_path_gap = max(single_path_gaps, default=0.0)
    maximum_unrelated_gap = max(unrelated_gaps, default=0.0)
    continuous = (
        len(arrivals) >= 10 and
        startup_delay is not None and startup_delay <= 1.0 and
        tail_gap is not None and tail_gap <= 1.0 and
        max(gaps, default=0.0) <= maximum_allowed_gap and
        maximum_single_path_gap <= args.maximum_single_path_gap and
        maximum_unrelated_gap <= args.maximum_gap
    )
    report = {
        "status": "PASS" if continuous else "FAIL",
        "rmw": os.environ.get("RMW_IMPLEMENTATION"),
        "started_at": started,
        "finished_at": finished,
        "message_count": len(arrivals),
        "first_arrival": arrivals[0] if arrivals else None,
        "last_arrival": arrivals[-1] if arrivals else None,
        "startup_delay_seconds": startup_delay,
        "tail_gap_seconds": tail_gap,
        "maximum_interarrival_seconds": max(gaps, default=None),
        "maximum_allowed_interarrival_seconds": maximum_allowed_gap,
        "measured_intentional_all_path_absence_seconds": measured_outage,
        "maximum_recovery_overhead_seconds": (
            args.maximum_recovery_overhead if args.fault_report else None),
        "maximum_single_path_interarrival_seconds": maximum_single_path_gap,
        "maximum_allowed_single_path_gap_seconds": args.maximum_single_path_gap,
        "maximum_unrelated_interarrival_seconds": maximum_unrelated_gap,
        "arrivals": arrivals,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    node.destroy_node()
    rclpy.shutdown()
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
