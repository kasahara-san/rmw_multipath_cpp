#!/usr/bin/env python3
"""Verified native ROS payload/acknowledgement, without motion instructions."""
import argparse,json,pathlib,time
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile,ReliabilityPolicy
from std_msgs.msg import String
p=argparse.ArgumentParser();p.add_argument('role',choices=['server','client']);p.add_argument('--seconds',type=float,default=75);p.add_argument('--output',type=pathlib.Path,required=True);a=p.parse_args()
rclpy.init();n=Node('physical_validation_'+a.role,enable_rosout=False,start_parameter_services=False)
q=QoSProfile(depth=2,reliability=ReliabilityPolicy.RELIABLE);body='multipath-real-cable-'*8192
report=dict(role=a.role,bytes=0,messages=0,windows=[],verified=True);count=0;window=time.monotonic();next_save=0;sequence=0
if a.role=='server':
 pub=n.create_publisher(String,'/multipath_validation/ack',q)
 def receive(msg):
  global count
  prefix,received=msg.data.split(':',1)
  if received!=body:raise AssertionError('payload corruption')
  report['bytes']+=len(received);report['messages']+=1;count+=len(received);pub.publish(String(data=prefix))
 sub=n.create_subscription(String,'/multipath_validation/data',receive,q)
else:
 pub=n.create_publisher(String,'/multipath_validation/data',q)
 def send():
  global sequence
  sequence+=1;pub.publish(String(data=str(sequence)+':'+body))
 def ack(msg):
  global count
  assert 0<int(msg.data)<=sequence
  report['bytes']+=len(body);report['messages']+=1;count+=len(body)
 timer=n.create_timer(.02,send);sub=n.create_subscription(String,'/multipath_validation/ack',ack,q)
end=time.monotonic()+a.seconds
try:
 while time.monotonic()<end:
  rclpy.spin_once(n,timeout_sec=.02);now=time.monotonic()
  if now-window>=1:
   report['windows'].append(dict(wall_time=time.time(),bytes=count,seconds=now-window));window=now;count=0
   tmp=a.output.with_suffix('.tmp');tmp.write_text(json.dumps(report));tmp.replace(a.output)
 report['status']='PASS' if report['messages']>5 else 'FAIL'
except KeyboardInterrupt:report['status']='PASS' if report['messages']>5 else 'FAIL'
except Exception as e:report.update(status='FAIL',error=str(e),verified=False)
finally:
 a.output.write_text(json.dumps(report,indent=2));n.destroy_node();rclpy.try_shutdown()
