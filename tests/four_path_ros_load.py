#!/usr/bin/env python3
"""Bounded ROS Best Effort load for native multipath byte accounting."""
import argparse,json,time
from pathlib import Path
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile,ReliabilityPolicy
from std_msgs.msg import String

p=argparse.ArgumentParser();p.add_argument('role',choices=('publish','subscribe'))
p.add_argument('--seconds',type=float,default=20);p.add_argument('--bytes',type=int,default=200000)
p.add_argument('--hz',type=float,default=40);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
if not 1<=a.hz<=100 or not 1000<=a.bytes<=500000:raise ValueError('bounded test load required')
rclpy.init();node=Node('four_path_ros_load_'+a.role,enable_rosout=False,start_parameter_services=False)
q=QoSProfile(depth=2,reliability=ReliabilityPolicy.BEST_EFFORT)
report={'status':'FAIL','role':a.role,'messages':0,'payload_bytes':0,'seconds':a.seconds}
try:
 if a.role=='publish':
  pub=node.create_publisher(String,'/multipath_test/best_effort',q);seq=0
  body='x'*(a.bytes-32);start=time.monotonic();next_send=start
  while time.monotonic()-start<a.seconds:
   now=time.monotonic()
   if now>=next_send:
    value=f'{seq:020d}:'+body;pub.publish(String(data=value));seq+=1
    report['messages']+=1;report['payload_bytes']+=len(value);next_send+=1/a.hz
   rclpy.spin_once(node,timeout_sec=min(.005,max(0,next_send-time.monotonic())))
 else:
  last=-1
  def receive(msg):
   nonlocal_last=int(msg.data.split(':',1)[0])
   nonlocal_state[0]=max(nonlocal_state[0],nonlocal_last)
   report['messages']+=1;report['payload_bytes']+=len(msg.data)
  nonlocal_state=[last]
  sub=node.create_subscription(String,'/multipath_test/best_effort',receive,q)
  start=time.monotonic()
  while time.monotonic()-start<a.seconds:rclpy.spin_once(node,timeout_sec=.05)
  report['last_sequence']=nonlocal_state[0]
 report['status']='PASS' if report['messages']>5 and report['payload_bytes']>a.bytes*5 else 'FAIL'
except Exception as error:report['error']=type(error).__name__+': '+str(error)
finally:
 a.output.parent.mkdir(parents=True,exist_ok=True);a.output.write_text(json.dumps(report,indent=2)+'\n')
 node.destroy_node();rclpy.try_shutdown()
print(json.dumps(report));raise SystemExit(report['status']!='PASS')
