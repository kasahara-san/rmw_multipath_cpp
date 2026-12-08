#!/usr/bin/env python3
"""Real ROS 2 endpoints for isolated RMW tests. Never addresses physical robots."""
import argparse
import json
from pathlib import Path
import time

import rclpy
from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
from rclpy.executors import MultiThreadedExecutor
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
from example_interfaces.srv import AddTwoInts
from example_interfaces.action import Fibonacci
from std_msgs.msg import String
from action_msgs.msg import GoalStatusArray


def spin_until(node, predicate, timeout=10):
    end = time.monotonic() + timeout
    while rclpy.ok() and not predicate() and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=.05)
    if not predicate():
        raise TimeoutError('ROS condition not reached')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('role', choices=['listen', 'publish', 'server', 'client', 'local-probe', 'frequency-probe'])
    parser.add_argument('--require-filtering', action='store_true')
    parser.add_argument('--rpc-only', action='store_true', help='Validate Services/Actions while a different Topic class is intentionally blocked')
    parser.add_argument('--live-only', action='store_true', help='For link-fault trials, require live Topic/Service/Action traffic but do not require a sample published before the fault')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rclpy.init()
    node = Node('multipath_test_' + args.role.replace('-', '_'))
    report = {'status': 'FAIL', 'role': args.role}
    action = None
    extra_action = None
    try:
        if args.role == 'listen':
            received = []
            sub = node.create_subscription(String, '/chatter', lambda m: received.append(m.data), 10)
            spin_until(node, lambda: len(received) >= 3)
            report['received'] = received
        elif args.role == 'publish':
            pub = node.create_publisher(String, '/chatter', 10)
            i = 0
            end = time.monotonic() + 10
            while time.monotonic() < end:
                pub.publish(String(data='multipath-python-' + str(i)))
                i += 1
                rclpy.spin_once(node, timeout_sec=.1)
            report['published'] = i
        elif args.role == 'server':
            node.declare_parameter('answer', 42)
            def add(request, response):
                response.sum = request.a + request.b
                return response
            service = node.create_service(AddTwoInts, '/multipath_test/add', add)
            private_service = node.create_service(AddTwoInts, '/multipath_test/private_add', add)
            def execute(handle):
                sequence = [0, 1]
                for _ in range(handle.request.order):
                    if handle.is_cancel_requested:
                        handle.canceled()
                        return Fibonacci.Result(sequence=sequence)
                    sequence.append(sequence[-1] + sequence[-2])
                    handle.publish_feedback(Fibonacci.Feedback(sequence=sequence))
                    time.sleep(.03)
                handle.succeed()
                return Fibonacci.Result(sequence=sequence)
            action = ActionServer(node, Fibonacci, '/multipath_test/fibonacci', execute,
                                  callback_group=ReentrantCallbackGroup(),
                                  goal_callback=lambda _: GoalResponse.ACCEPT,
                                  cancel_callback=lambda _: CancelResponse.ACCEPT)
            extra_action = ActionServer(node, Fibonacci, '/multipath_test/private_fibonacci', execute,
                                        callback_group=ReentrantCallbackGroup(),
                                        goal_callback=lambda _: GoalResponse.ACCEPT,
                                        cancel_callback=lambda _: CancelResponse.ACCEPT)
            transient = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                                   reliability=ReliabilityPolicy.RELIABLE)
            latched = node.create_publisher(String, '/multipath_test/latched', transient)
            latched.publish(String(data='persistent-before-subscription'))
            best = node.create_publisher(String, '/multipath_test/best_effort',
                                        QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT))
            spin_until(node, lambda: bool(node.get_publishers_info_by_topic('/multipath_test/best_effort')))
            infos = node.get_publishers_info_by_topic('/multipath_test/best_effort')
            assert all(info.qos_profile.reliability == ReliabilityPolicy.BEST_EFFORT for info in infos)
            secret = node.create_publisher(String, '/multipath_test/secret', 10)
            timer = node.create_timer(.03, lambda: (best.publish(String(data='best-effort')),
                                                  secret.publish(String(data='local-only'))))
            executor = MultiThreadedExecutor(num_threads=4)
            executor.add_node(node)
            try:
                executor.spin()
            finally:
                executor.shutdown()
        elif args.role == 'frequency-probe':
            received=[]
            sub=node.create_subscription(String,'/multipath_test/best_effort',lambda m:received.append(time.monotonic()),QoSProfile(depth=5,reliability=ReliabilityPolicy.BEST_EFFORT))
            spin_until(node,lambda:bool(received),10)
            first=received[0];end=first+4
            while time.monotonic()<end:rclpy.spin_once(node,timeout_sec=.02)
            samples=[t for t in received if t<=end]
            report.update(count=len(samples),window_seconds=4.,received_hz=(len(samples)-1)/(samples[-1]-samples[0]) if len(samples)>1 else 0)
        elif args.role == 'local-probe':
            received = []
            sub = node.create_subscription(String, '/multipath_test/secret', lambda m: received.append(m.data), 10)
            spin_until(node, lambda: len(received) >= 3)
            client = node.create_client(AddTwoInts, '/multipath_test/private_add')
            report['local_secret_count'] = len(received)
            report['local_services'] = node.get_service_names_and_types()
            assert client.wait_for_service(timeout_sec=5)
            future = client.call_async(AddTwoInts.Request(a=1,b=2))
            spin_until(node,future.done)
            assert future.result().sum == 3
            report.update(local_secret_count=len(received),local_private_service=True)
        else:
            latched, best, feedback, statuses = [], [], [], []
            transient = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                                   reliability=ReliabilityPolicy.RELIABLE)
            subscriptions = [
                node.create_subscription(String, '/multipath_test/latched', lambda m: latched.append(m.data), transient),
                node.create_subscription(String, '/multipath_test/best_effort', lambda m: best.append(m.data),
                                         QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)),
                node.create_subscription(GoalStatusArray, '/multipath_test/fibonacci/_action/status',
                                         lambda m: statuses.extend(s.status for s in m.status_list), transient),
            ]
            client = node.create_client(AddTwoInts, '/multipath_test/add')
            if not client.wait_for_service(timeout_sec=10):
                raise TimeoutError('Service discovery')
            future = client.call_async(AddTwoInts.Request(a=17, b=25))
            report['stage']='service_reply'
            spin_until(node, future.done)
            assert future.result().sum == 42
            report.update(service_sum=42,stage='transient_local_and_best_effort')
            spin_until(node, lambda: (args.live_only or bool(latched)) and
                       (args.rpc_only or len(best) >= 3))
            report.update(service_sum=42, transient_local=latched, best_effort_count=len(best))
            action = ActionClient(node, Fibonacci, '/multipath_test/fibonacci')
            if not action.wait_for_server(timeout_sec=10):
                raise TimeoutError('Action discovery')
            sent = time.monotonic()
            goal = action.send_goal_async(Fibonacci.Goal(order=8), feedback_callback=lambda m: feedback.append(m.feedback.sequence))
            spin_until(node, goal.done)
            handle = goal.result()
            assert handle.accepted
            report['goal_accept_ms'] = (time.monotonic()-sent)*1000
            result = handle.get_result_async()
            spin_until(node, result.done)
            assert result.result().status == 4 and feedback
            report.update(result_status=4, feedback_count=len(feedback))
            goal = action.send_goal_async(Fibonacci.Goal(order=30))
            spin_until(node, goal.done)
            handle = goal.result()
            assert handle.accepted
            sent = time.monotonic()
            canceled = handle.cancel_goal_async()
            spin_until(node, canceled.done)
            assert canceled.result().return_code == 0 and canceled.result().goals_canceling
            report['cancel_ms'] = (time.monotonic()-sent)*1000
            result = handle.get_result_async()
            spin_until(node, result.done)
            assert result.result().status == 5
            spin_until(node, lambda: 4 in statuses and 5 in statuses)
            report.update(cancel_status=5, statuses=statuses)
            if args.require_filtering:
                assert not node.get_publishers_info_by_topic('/multipath_test/secret'), 'private Publisher leaked into remote graph'
                names = dict(node.get_service_names_and_types())
                assert '/multipath_test/private_add' not in names
                assert '/multipath_test_server/get_parameters' not in names
                private = node.create_client(AddTwoInts, '/multipath_test/private_add')
                assert not private.wait_for_service(timeout_sec=1)
                forbidden = []
                sub = node.create_subscription(String, '/multipath_test/secret', lambda m: forbidden.append(m.data), 10)
                end = time.monotonic()+1.5
                while time.monotonic()<end:rclpy.spin_once(node,timeout_sec=.05)
                assert not forbidden, 'private data crossed WAN'
                report.update(private_graph_blocked=True,private_service_blocked=True,private_payload_count=0)
        report['status'] = 'PASS'
    except KeyboardInterrupt:
        report.update(status='PASS' if args.role == 'server' else 'FAIL', shutdown='test harness interrupt')
    except Exception as e:
        report['error'] = str(e)
        if args.role=='client':report['received_before_failure']=dict(latched=latched,best_effort=len(best),feedback=len(feedback),statuses=statuses)
        report['graph_at_failure']=dict(topics=node.get_topic_names_and_types(),services=node.get_service_names_and_types())
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2)+'\n')
        if action is not None:
            action.destroy()
        if extra_action is not None:
            extra_action.destroy()
        node.destroy_node()
        rclpy.try_shutdown()
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
