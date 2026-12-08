#!/usr/bin/env python3
"""Generic two-robot ROS endpoints for the isolated namespace integration test."""
import argparse
import json
from pathlib import Path
import time

import rclpy
from example_interfaces.action import Fibonacci
from geometry_msgs.msg import PoseStamped
from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_srvs.srv import Trigger


def spin(node, condition, timeout=15):
    end = time.monotonic() + timeout
    while rclpy.ok() and not condition() and time.monotonic() < end:
        rclpy.spin_once(node, timeout_sec=0.03)
    if not condition():
        raise TimeoutError("ROS condition not reached")


def server(robot, output):
    name = robot.replace("-", "_")
    node = rclpy.create_node(name + "_server")
    action = None
    try:
        def reset(_request, response):
            response.success = True
            response.message = robot
            return response

        node.create_service(Trigger, f"/{name}/reset", reset)

        def execute(handle):
            sequence = [0, 1]
            for _ in range(handle.request.order):
                if handle.is_cancel_requested:
                    handle.canceled()
                    return Fibonacci.Result(sequence=sequence)
                sequence.append(sequence[-1] + sequence[-2])
                handle.publish_feedback(Fibonacci.Feedback(sequence=sequence))
                time.sleep(0.02)
            handle.succeed()
            return Fibonacci.Result(sequence=sequence)

        action = ActionServer(node, Fibonacci, f"/{name}/fibonacci", execute,
            callback_group=ReentrantCallbackGroup(),
            goal_callback=lambda _: GoalResponse.ACCEPT,
            cancel_callback=lambda _: CancelResponse.ACCEPT)
        pose = node.create_publisher(PoseStamped, f"/{name}/pose",
            QoSProfile(depth=4, reliability=ReliabilityPolicy.BEST_EFFORT))
        value = 1.0 if name == "robot_a" else 2.0
        def publish_pose():
            message = PoseStamped()
            message.pose.position.x = value
            pose.publish(message)
        node.create_timer(0.05, publish_pose)
        executor = MultiThreadedExecutor(num_threads=4)
        executor.add_node(node)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps({"status": "READY", "robot": robot}) + "\n")
        executor.spin()
    finally:
        if action is not None:
            action.destroy()
        node.destroy_node()


def client(output, robots):
    node = rclpy.create_node("multi_robot_control_client")
    report = {"status": "FAIL", "robots": {}}
    actions = []
    try:
        for robot in robots:
            name = robot.replace("-", "_")
            positions = []
            node.create_subscription(PoseStamped, f"/{name}/pose",
                lambda message, target=positions: target.append(message.pose.position.x),
                QoSProfile(depth=4, reliability=ReliabilityPolicy.BEST_EFFORT))
            service = node.create_client(Trigger, f"/{name}/reset")
            if not service.wait_for_service(timeout_sec=15):
                raise TimeoutError(robot + " service discovery")
            response = service.call_async(Trigger.Request())
            spin(node, response.done)
            action = ActionClient(node, Fibonacci, f"/{name}/fibonacci")
            actions.append(action)
            if not action.wait_for_server(timeout_sec=15):
                raise TimeoutError(robot + " action discovery")
            feedback = []
            goal = action.send_goal_async(Fibonacci.Goal(order=7),
                feedback_callback=lambda value, target=feedback: target.append(value.feedback.sequence))
            spin(node, goal.done)
            result = goal.result().get_result_async()
            spin(node, result.done)
            spin(node, lambda: len(positions) >= 3)
            expected = 1.0 if name == "robot_a" else 2.0
            if response.result().message != robot or result.result().status != 4 or not feedback:
                raise AssertionError(robot + " RPC identity mismatch")
            if any(value != expected for value in positions):
                raise AssertionError(robot + " pose stream crossed another robot")
            report["robots"][robot] = {
                "service_identity": response.result().message,
                "action_status": result.result().status,
                "feedback_count": len(feedback),
                "pose_samples": len(positions),
                "pose_value": expected,
            }
        report["status"] = "PASS"
    except Exception as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n")
        for action in actions:
            action.destroy()
        node.destroy_node()
    return report["status"] != "PASS"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=["server", "client"])
    parser.add_argument("--robot", choices=["robot-a", "robot-b"])
    parser.add_argument("--robots", nargs="+", default=["robot-a", "robot-b"])
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    rclpy.init()
    try:
        if arguments.role == "server":
            if not arguments.robot:
                parser.error("server requires --robot")
            server(arguments.robot, arguments.output)
            return 0
        return client(arguments.output, arguments.robots)
    finally:
        rclpy.try_shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
