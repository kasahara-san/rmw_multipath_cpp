#!/usr/bin/env python3
"""Bounded ROS 2 performance workload with Reliable Topic, Service and Action.

This generic harness never sends a machinery command.  All latency clocks are
local monotonic clocks, so the report contains round-trip/application response
times rather than unsynchronised one-way estimates.
"""
import argparse
import json
import math
import os
from pathlib import Path
import statistics
import time

import rclpy
from action_msgs.msg import GoalStatusArray
from example_interfaces.action import Fibonacci
from example_interfaces.srv import AddTwoInts
from rclpy.action import ActionClient, ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String


def summary(values):
    values = sorted(values)
    if not values:
        return {'count':0,'mean':None,'median':None,'p95':None,'max':None}
    index = min(len(values)-1, max(0, math.ceil(.95*len(values))-1))
    return {'count':len(values), 'mean':statistics.fmean(values),
            'median':statistics.median(values), 'p95':values[index], 'max':values[-1]}


def process_totals():
    ticks = rss = 0; rows=[]
    page = os.sysconf('SC_PAGE_SIZE'); me=os.getpid()
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit(): continue
        try:
            command=(entry/'cmdline').read_bytes().replace(b'\0',b' ').decode(errors='replace')
            if not (int(entry.name)==me or any(word in command for word in
                    ('rmw_zenohd','multipath-mqvpn','multipath-ssserver','performance_peer.py'))):
                continue
            fields=(entry/'stat').read_text().split(); memory=(entry/'statm').read_text().split()
            ticks += int(fields[13])+int(fields[14]); rss += int(memory[1])*page
            rows.append({'pid':int(entry.name),'command':command[:160]})
        except (OSError,ValueError,IndexError): pass
    return {'ticks':ticks,'rss_bytes':rss,'processes':rows}


class ResourceMeter:
    def __init__(self):
        self.start=time.monotonic();self.first=process_totals();self.max_rss=self.first['rss_bytes']
    def sample(self): self.max_rss=max(self.max_rss,process_totals()['rss_bytes'])
    def finish(self):
        end=process_totals();seconds=max(.001,time.monotonic()-self.start)
        return {'cpu_percent_one_core':max(0,end['ticks']-self.first['ticks'])/
                os.sysconf(os.sysconf_names['SC_CLK_TCK'])/seconds*100,
                'max_rss_bytes':self.max_rss,'elapsed_seconds':seconds,
                'processes':end['processes']}


def wait(node, predicate, timeout):
    end=time.monotonic()+timeout
    while not predicate():
        if time.monotonic()>=end: raise TimeoutError('ROS operation timed out')
        rclpy.spin_once(node,timeout_sec=min(.02,max(0,end-time.monotonic())))


def server(args):
    node=Node('multipath_performance_server',enable_rosout=False,start_parameter_services=False)
    group=ReentrantCallbackGroup(); q=QoSProfile(depth=32,reliability=ReliabilityPolicy.RELIABLE)
    report={'role':'server','status':'FAIL','offered_messages':0,'offered_payload_bytes':0}
    pub=node.create_publisher(String,args.topic,q); body='x'*max(1,args.payload_bytes-32); sequence=0
    def publish():
        nonlocal sequence
        value=f'{sequence:020d}:{body}';pub.publish(String(data=value));sequence+=1
        report['offered_messages']+=1;report['offered_payload_bytes']+=len(value)
    timer=node.create_timer(1/args.hz,publish,callback_group=group)
    def add(request,response): response.sum=request.a+request.b;return response
    service=node.create_service(AddTwoInts,args.service,add,callback_group=group)
    def execute(handle):
        values=[0,1]
        for _ in range(handle.request.order):
            if handle.is_cancel_requested:
                handle.canceled();return Fibonacci.Result(sequence=values)
            values.append(values[-1]+values[-2]);handle.publish_feedback(Fibonacci.Feedback(sequence=values))
            time.sleep(.025)
        handle.succeed();return Fibonacci.Result(sequence=values)
    action=ActionServer(node,Fibonacci,args.action,execute,callback_group=group,
        goal_callback=lambda _:GoalResponse.ACCEPT,cancel_callback=lambda _:CancelResponse.ACCEPT)
    meter=ResourceMeter();executor=MultiThreadedExecutor(num_threads=4);executor.add_node(node)
    started=time.monotonic()
    try:
        while time.monotonic()-started<args.seconds:
            executor.spin_once(timeout_sec=.1);meter.sample()
        report['status']='PASS'
    except KeyboardInterrupt: report['status']='PASS'
    except Exception as error: report['error']=type(error).__name__+': '+str(error)
    finally:
        report['elapsed_seconds']=time.monotonic()-started
        report['offered_mbps']=report['offered_payload_bytes']*8/report['elapsed_seconds']/1e6
        report['resources']=meter.finish();action.destroy();executor.shutdown();node.destroy_node()
    return report


def client(args):
    node=Node('multipath_performance_client',enable_rosout=False,start_parameter_services=False)
    q=QoSProfile(depth=128,reliability=ReliabilityPolicy.RELIABLE)
    received=[];windows={};first_sequence=None;last_sequence=None;feedback_times=[];statuses=[]
    start=time.monotonic()
    def topic(message):
        nonlocal first_sequence,last_sequence
        now=time.monotonic(); sequence=int(message.data.split(':',1)[0])
        first_sequence=sequence if first_sequence is None else min(first_sequence,sequence)
        last_sequence=sequence if last_sequence is None else max(last_sequence,sequence)
        received.append((now,sequence,len(message.data)));bucket=int(now-start)
        windows[bucket]=windows.get(bucket,0)+len(message.data)
    subscriptions=[node.create_subscription(String,args.topic,topic,q),
        node.create_subscription(GoalStatusArray,args.action+'/_action/status',
            lambda m:statuses.extend(s.status for s in m.status_list),10)]
    service=node.create_client(AddTwoInts,args.service); action=ActionClient(node,Fibonacci,args.action)
    report={'role':'client','status':'FAIL','service_ms':[],'goal_accept_ms':[],
            'action_total_ms':[],'cancel_ms':[],'service_successes':0,'service_timeouts':0,
            'goals_issued':0,'goals_succeeded':0,'goals_failed':0,'goal_timeouts':0,
            'cancels_issued':0,'cancels_succeeded':0,'cancel_timeouts':0}
    meter=ResourceMeter(); next_rpc=start
    try:
        wait(node,lambda:service.service_is_ready(),10);wait(node,lambda:action.server_is_ready(),10)
        while time.monotonic()-start<args.seconds:
            now=time.monotonic()
            if now<next_rpc:
                rclpy.spin_once(node,timeout_sec=min(.03,next_rpc-now));meter.sample();continue
            next_rpc=max(next_rpc+args.rpc_period,now+.05)
            sent=time.monotonic();future=service.call_async(AddTwoInts.Request(a=17,b=25))
            try:
                wait(node,future.done,args.timeout);assert future.result().sum==42
                report['service_successes']+=1;report['service_ms'].append((time.monotonic()-sent)*1000)
            except Exception: report['service_timeouts']+=1
            # One completed goal followed by one canceled goal each cycle.
            report['goals_issued']+=1;feedback=[];sent=time.monotonic()
            future=action.send_goal_async(Fibonacci.Goal(order=6),
                feedback_callback=lambda _: (feedback.append(time.monotonic()),feedback_times.append(time.monotonic())))
            try:
                wait(node,future.done,args.timeout);handle=future.result()
                if not handle.accepted: raise RuntimeError('goal rejected')
                report['goal_accept_ms'].append((time.monotonic()-sent)*1000)
                result=handle.get_result_async();wait(node,result.done,args.timeout)
                if result.result().status!=4: raise RuntimeError('goal did not succeed')
                report['goals_succeeded']+=1;report['action_total_ms'].append((time.monotonic()-sent)*1000)
            except TimeoutError: report['goal_timeouts']+=1
            except Exception: report['goals_failed']+=1
            report['goals_issued']+=1;report['cancels_issued']+=1;sent=time.monotonic()
            future=action.send_goal_async(Fibonacci.Goal(order=100))
            try:
                wait(node,future.done,args.timeout);handle=future.result()
                if not handle.accepted: raise RuntimeError('cancel goal rejected')
                report['goal_accept_ms'].append((time.monotonic()-sent)*1000)
                time.sleep(.05);cancel_start=time.monotonic();canceled=handle.cancel_goal_async()
                wait(node,canceled.done,args.timeout)
                if canceled.result().return_code!=0: raise RuntimeError('cancel refused')
                report['cancel_ms'].append((time.monotonic()-cancel_start)*1000)
                result=handle.get_result_async();wait(node,result.done,args.timeout)
                if result.result().status!=5: raise RuntimeError('cancel status missing')
                report['cancels_succeeded']+=1;report['goals_succeeded']+=1
            except TimeoutError: report['cancel_timeouts']+=1;report['goal_timeouts']+=1
            except Exception: report['goals_failed']+=1
            meter.sample()
        report['status']='PASS'
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)
    finally:
        elapsed=max(.001,time.monotonic()-start);times=[x[0] for x in received]
        span=(last_sequence-first_sequence+1) if first_sequence is not None else 0
        unique=len({x[1] for x in received});missing=max(0,span-unique)
        gaps=[(b[0]-a[0])*1000 for a,b in zip(received,received[1:])]
        feedback_gaps=[(b-a)*1000 for a,b in zip(feedback_times,feedback_times[1:])]
        report.update(elapsed_seconds=elapsed,received_messages=len(received),
            received_payload_bytes=sum(x[2] for x in received),sequence_span=span,
            missing_messages=missing,message_success_rate=(unique/span if span else 0),
            goodput_mbps=sum(x[2] for x in received)*8/elapsed/1e6,
            interarrival_ms=summary(gaps),max_communication_gap_ms=max(gaps,default=None),
            service_latency_ms=summary(report.pop('service_ms')),
            goal_accept_latency_ms=summary(report.pop('goal_accept_ms')),
            action_total_latency_ms=summary(report.pop('action_total_ms')),
            cancel_latency_ms=summary(report.pop('cancel_ms')),
            feedback_interval_ms=summary(feedback_gaps),statuses=statuses,
            action_success_rate=(report['goals_succeeded']/report['goals_issued'] if report['goals_issued'] else 0),
            service_success_rate=(report['service_successes']/(report['service_successes']+report['service_timeouts'])
                                  if report['service_successes']+report['service_timeouts'] else 0),
            windows=[{'second':i,'bytes':windows.get(i,0),'goodput_mbps':windows.get(i,0)*8/1e6}
                     for i in range(math.ceil(elapsed))],resources=meter.finish())
        action.destroy();node.destroy_node()
    return report


def main():
    parser=argparse.ArgumentParser();parser.add_argument('role',choices=('server','client'))
    parser.add_argument('--seconds',type=float,default=30);parser.add_argument('--payload-bytes',type=int,default=50000)
    parser.add_argument('--hz',type=float,default=50);parser.add_argument('--rpc-period',type=float,default=2)
    parser.add_argument('--timeout',type=float,default=5);parser.add_argument('--topic',default='/multipath_benchmark/data')
    parser.add_argument('--service',default='/multipath_test/add');parser.add_argument('--action',default='/multipath_test/fibonacci')
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    if not 1000<=args.payload_bytes<=500000 or not 1<=args.hz<=200 or not 1<=args.seconds<=180:
        raise ValueError('bounded experiment parameters required')
    rclpy.init();report=server(args) if args.role=='server' else client(args);rclpy.try_shutdown()
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report));return int(report['status']!='PASS')


if __name__=='__main__':raise SystemExit(main())
