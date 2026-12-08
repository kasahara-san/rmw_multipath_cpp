#!/usr/bin/env python3
"""Exercise an already-established ROS graph before and during a link fault."""
import argparse,json,time
from pathlib import Path

import rclpy
from rclpy.action import ActionClient
from rclpy.node import Node
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts


def spin(node,predicate,timeout=10):
    deadline=time.monotonic()+timeout
    while rclpy.ok() and not predicate() and time.monotonic()<deadline:
        rclpy.spin_once(node,timeout_sec=.03)
    if not predicate():raise TimeoutError('ROS condition not reached')


def service(node,client,a,b):
    future=client.call_async(AddTwoInts.Request(a=a,b=b));spin(node,future.done)
    return future.result().sum


def goal(node,client,order):
    sent=time.monotonic();future=client.send_goal_async(Fibonacci.Goal(order=order));spin(node,future.done)
    handle=future.result()
    if not handle.accepted:raise RuntimeError('Action goal rejected')
    result=handle.get_result_async();spin(node,result.done)
    return dict(status=result.result().status,latency_ms=(time.monotonic()-sent)*1000)


def main():
    p=argparse.ArgumentParser();p.add_argument('--ready',type=Path,required=True);p.add_argument('--trigger',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--trigger-timeout',type=float,default=120.0);a=p.parse_args()
    a.ready.unlink(missing_ok=True);a.trigger.unlink(missing_ok=True)
    rclpy.init();node=Node('multipath_established_failover_client');report={'status':'FAIL'}
    action=None
    try:
        client=node.create_client(AddTwoInts,'/multipath_test/add')
        if not client.wait_for_service(timeout_sec=15):raise TimeoutError('initial Service discovery')
        action=ActionClient(node,Fibonacci,'/multipath_test/fibonacci')
        if not action.wait_for_server(timeout_sec=15):raise TimeoutError('initial Action discovery')
        report['before_fault']={'service_sum':service(node,client,19,23),'action':goal(node,action,7)}
        a.ready.parent.mkdir(parents=True,exist_ok=True);a.ready.write_text(json.dumps(report['before_fault'])+'\n')
        deadline=time.monotonic()+a.trigger_timeout
        while not a.trigger.exists() and time.monotonic()<deadline:rclpy.spin_once(node,timeout_sec=.03)
        if not a.trigger.exists():raise TimeoutError('fault trigger')
        started=time.monotonic()
        after={'service_sum':service(node,client,20,22),'action':goal(node,action,8)}
        future=action.send_goal_async(Fibonacci.Goal(order=30));spin(node,future.done)
        handle=future.result()
        if not handle.accepted:raise RuntimeError('cancel goal rejected')
        canceled=handle.cancel_goal_async();spin(node,canceled.done)
        result=handle.get_result_async();spin(node,result.done)
        after.update(cancel_return_code=canceled.result().return_code,cancel_status=result.result().status,
                     elapsed_ms=(time.monotonic()-started)*1000)
        if after['service_sum']!=42 or after['action']['status']!=4 or after['cancel_return_code']!=0 or after['cancel_status']!=5:
            raise AssertionError(after)
        report.update(status='PASS',after_fault=after)
    except Exception as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(report,indent=2)+'\n')
        if action is not None:action.destroy()
        node.destroy_node();rclpy.try_shutdown()
    print(json.dumps(report,indent=2));return report['status']!='PASS'


if __name__=='__main__':raise SystemExit(main())
