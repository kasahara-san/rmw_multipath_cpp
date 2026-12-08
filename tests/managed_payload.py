#!/usr/bin/env python3
"""Bounded real ROS UDP payload, with per-second verified reception windows."""
import argparse,json,pathlib,time
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile,ReliabilityPolicy
from std_msgs.msg import String
p=argparse.ArgumentParser();p.add_argument('role',choices=('publish','receive'));p.add_argument('--seconds',type=float,default=24);p.add_argument('--output',type=pathlib.Path,required=True);a=p.parse_args()
rclpy.init();n=Node('managed_payload_'+a.role,enable_rosout=False,start_parameter_services=False)
q=QoSProfile(depth=10,reliability=ReliabilityPolicy.BEST_EFFORT);rows=[]
if a.role=='publish':
 pub=n.create_publisher(String,'/multipath_test/best_effort',q);msg=String(data='measured:'+'x'*1000);timer=n.create_timer(.002,lambda:pub.publish(msg))
else:
 def receive(msg):
  if msg.data=='measured:'+'x'*1000:rows.append(time.time())
 sub=n.create_subscription(String,'/multipath_test/best_effort',receive,q)
end=time.monotonic()+a.seconds;next_save=0
def save():
 temporary=a.output.with_suffix('.tmp');temporary.write_text(json.dumps(dict(role=a.role,received=len(rows),timestamps=rows)));temporary.replace(a.output)
try:
 while rclpy.ok() and time.monotonic()<end:
  rclpy.spin_once(n,timeout_sec=.02)
  if time.monotonic()>=next_save:save();next_save=time.monotonic()+.5
except KeyboardInterrupt:pass
finally:
 save()
 n.destroy_node();rclpy.try_shutdown()
