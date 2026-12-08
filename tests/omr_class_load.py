#!/usr/bin/env python3
"""Sustained per-class ROS 2 load for the two-PC OpenMPTCProuter verification.

The topic names match the rules in the letnote verification policy:
  /multipath_test/latched      history class  (MPTCP,  priority 1, reliable)
  /multipath_test/best_effort  state class    (MPQUIC, priority 3, best effort)
  /multipath_test/add          command class  (MPQUIC, priority 1, service)
  /multipath_test/secret       not listed     (must stay on the publishing PC)

``publish`` runs on the robot PC, ``receive`` on the control PC.  The receiver
writes one JSON report with counts, rates and service round-trip times.
"""
import argparse
import json
from pathlib import Path
import statistics
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from example_interfaces.srv import AddTwoInts
from std_msgs.msg import String

RELIABLE = QoSProfile(depth=50, reliability=ReliabilityPolicy.RELIABLE,
                      durability=DurabilityPolicy.TRANSIENT_LOCAL)
BEST_EFFORT = QoSProfile(depth=50, reliability=ReliabilityPolicy.BEST_EFFORT)


def publish(node, args):
    history = node.create_publisher(String, '/multipath_test/latched', RELIABLE)
    state = node.create_publisher(String, '/multipath_test/best_effort', BEST_EFFORT)
    secret = node.create_publisher(String, '/multipath_test/secret', 10)
    node.create_service(AddTwoInts, '/multipath_test/add',
                        lambda request, response: setattr(response, 'sum', request.a + request.b) or response)
    payload = 'x' * args.size
    counter = {'n': 0}

    def tick():
        n = counter['n']
        counter['n'] += 1
        stamp = f'{n}:{time.time():.6f}:'
        history.publish(String(data=stamp + payload))
        state.publish(String(data=stamp + payload))
        secret.publish(String(data=stamp))
    node.create_timer(1.0 / args.rate, tick)
    end = time.monotonic() + args.duration
    while rclpy.ok() and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=0.01)
    return {'published_per_topic': counter['n'], 'rate_hz': args.rate, 'payload_bytes': args.size}


def receive(node, args):
    rows = {'history': [], 'state': [], 'secret': []}

    def handler(name):
        def callback(message):
            sequence, sent, _ = message.data.split(':', 2)
            rows[name].append((int(sequence), time.time() - float(sent)))
        return callback
    node.create_subscription(String, '/multipath_test/latched', handler('history'), RELIABLE)
    node.create_subscription(String, '/multipath_test/best_effort', handler('state'), BEST_EFFORT)
    node.create_subscription(String, '/multipath_test/secret', handler('secret'), 10)
    client = node.create_client(AddTwoInts, '/multipath_test/add')
    if not client.wait_for_service(timeout_sec=20):
        raise TimeoutError('command-class service was not discovered')
    rtts = []
    end = time.monotonic() + args.duration
    next_call = time.monotonic()
    pending = None
    while rclpy.ok() and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=0.01)
        if pending is None and time.monotonic() >= next_call:
            pending = (time.monotonic(), client.call_async(AddTwoInts.Request(a=20, b=22)))
        if pending is not None and pending[1].done():
            if pending[1].result().sum != 42:
                raise AssertionError('wrong service result')
            rtts.append((time.monotonic() - pending[0]) * 1000)
            pending = None
            next_call = time.monotonic() + 0.1

    def summary(values):
        if not values:
            return {'received': 0}
        sequences = sorted({s for s, _ in values})
        latency = [d * 1000 for _, d in values]
        return {'received': len(values), 'first_sequence': sequences[0], 'last_sequence': sequences[-1],
                'unique': len(sequences),
                'latency_ms': {'median': statistics.median(latency),
                               'p95': sorted(latency)[int(len(latency) * 0.95) - 1] if len(latency) > 1 else latency[0],
                               'max': max(latency)}}
    return {'history_mptcp': summary(rows['history']), 'state_mpquic': summary(rows['state']),
            'secret_unlisted': {'received': len(rows['secret'])},
            'command_service': {'calls': len(rtts),
                                'rtt_ms': {'median': statistics.median(rtts), 'max': max(rtts)} if rtts else None},
            'note': 'latency uses both PC clocks; compare classes, not absolute values'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('role', choices=['publish', 'receive'])
    parser.add_argument('--duration', type=float, default=30)
    parser.add_argument('--rate', type=float, default=50)
    parser.add_argument('--size', type=int, default=4000)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rclpy.init()
    node = Node('multipath_load_' + args.role)
    report = {'role': args.role, 'status': 'FAIL'}
    try:
        report.update(publish(node, args) if args.role == 'publish' else receive(node, args))
        report['status'] = 'PASS'
    except Exception as error:  # report the failure instead of a traceback only
        report['error'] = str(error)
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + '\n')
        node.destroy_node()
        rclpy.try_shutdown()
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
