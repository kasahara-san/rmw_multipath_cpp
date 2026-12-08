#!/usr/bin/env python3
"""Real ROS Action and Topic measurements, with saturated low-priority traffic."""
import argparse,json,pathlib,statistics,threading,time
import rclpy
from rclpy.node import Node
from rclpy.action import ActionServer,ActionClient,GoalResponse,CancelResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.qos import QoSProfile,ReliabilityPolicy
from rclpy.serialization import serialize_message
from example_interfaces.action import Fibonacci
from std_msgs.msg import String,Float64
p=argparse.ArgumentParser();p.add_argument('--site',required=True);p.add_argument('--output',type=pathlib.Path,required=True);p.add_argument('--bulk-best-effort',action='store_true');a=p.parse_args();other='b' if a.site=='a' else 'a'
rclpy.init();n=Node('multipath_qos_'+a.site,enable_rosout=False,start_parameter_services=False)
latencies=[];received=[];bulk=[0];group=ReentrantCallbackGroup()
def execute(handle):
 for i in range(handle.request.order):
  if handle.is_cancel_requested:handle.canceled();return Fibonacci.Result(sequence=[i])
  handle.publish_feedback(Fibonacci.Feedback(sequence=[i]));time.sleep(.01)
 handle.succeed();return Fibonacci.Result(sequence=[42])
server=ActionServer(n,Fibonacci,'/bench/'+a.site+'/action',execute,goal_callback=lambda _:GoalResponse.ACCEPT,cancel_callback=lambda _:CancelResponse.ACCEPT,callback_group=group)
client=ActionClient(n,Fibonacci,'/bench/'+other+'/action',callback_group=group)
bulk_qos=QoSProfile(depth=1,reliability=ReliabilityPolicy.BEST_EFFORT if a.bulk_best_effort else ReliabilityPolicy.RELIABLE)
low=n.create_publisher(String,'/bench/'+a.site+'/bulk',bulk_qos)
high=n.create_publisher(Float64,'/bench/'+a.site+'/high',QoSProfile(depth=1,reliability=ReliabilityPolicy.BEST_EFFORT))
message=String(data='x'*20000)
timers=[n.create_timer(.005,lambda:low.publish(message)),n.create_timer(.05,lambda:high.publish(Float64(data=time.time())))]
def high_cb(m):latencies.append(max(0,(time.time()-m.data)*1000));received.append(time.monotonic())
def low_cb(raw):bulk[0]+=len(raw)
subs=[n.create_subscription(Float64,'/bench/'+other+'/high',high_cb,QoSProfile(depth=1,reliability=ReliabilityPolicy.BEST_EFFORT)),n.create_subscription(String,'/bench/'+other+'/bulk',low_cb,bulk_qos,raw=True)]
executor=MultiThreadedExecutor(num_threads=4);executor.add_node(n);thread=threading.Thread(target=executor.spin,daemon=True);thread.start();report={'trials':[],'started_unix':time.time()}
def wait(f,timeout=8):
 end=time.monotonic()+timeout
 while not f.done() and time.monotonic()<end:time.sleep(.002)
 if not f.done():raise TimeoutError('Action response timeout; no duplicate Goal submitted')
 return f.result()
try:
 if not client.wait_for_server(timeout_sec=15):raise RuntimeError('Action discovery failed')
 time.sleep(2);started=time.monotonic()
 for i in range(10):
  row={'index':i}
  try:
   t=time.monotonic();handle=wait(client.send_goal_async(Fibonacci.Goal(order=10)));row['goal_accept_ms']=(time.monotonic()-t)*1000
   if not handle.accepted:raise RuntimeError('Goal rejected')
   time.sleep(.25);t=time.monotonic();result=wait(handle.get_result_async());row['result_reply_ms']=(time.monotonic()-t)*1000
   if result.status!=4:raise RuntimeError('Result unsuccessful')
   handle=wait(client.send_goal_async(Fibonacci.Goal(order=50)));time.sleep(.03)
   t=time.monotonic();response=wait(handle.cancel_goal_async());row['cancel_reply_ms']=(time.monotonic()-t)*1000
   if not response.goals_canceling:raise RuntimeError('Cancel rejected')
   result=wait(handle.get_result_async())
   if result.status!=5:raise RuntimeError('Cancel result wrong')
   row['status']='PASS'
  except Exception as e:row.update(status='FAIL',error=str(e))
  report['trials'].append(row);time.sleep(.15)
 duration=time.monotonic()-started
 report.update(status='PASS' if all(r['status']=='PASS' for r in report['trials']) else 'FAIL',action_success_rate=sum(r['status']=='PASS' for r in report['trials'])/10,high_topic_hz=(len(received)-1)/(received[-1]-received[0]) if len(received)>1 else 0,high_topic_latency_ms=latencies,low_topic_goodput_mbps=bulk[0]*8/(time.time()-report['started_unix'])/1e6)
except Exception as e:report.update(status='FAIL',error=str(e))
finally:
 report['finished_unix']=time.time();a.output.write_text(json.dumps(report,indent=2));deadline=time.monotonic()+10
 while not a.output.with_name(other+'-results.json').exists() and time.monotonic()<deadline:time.sleep(.1)
 time.sleep(.5);executor.shutdown(timeout_sec=3);server.destroy();client.destroy();n.destroy_node();rclpy.try_shutdown()
