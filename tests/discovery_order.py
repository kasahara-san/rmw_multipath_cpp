#!/usr/bin/env python3
"""Real one-shot ROS data arriving before its Publisher discovery token."""
import json,os,pathlib,signal,socket,subprocess,time,sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'control'))
import argparse
parser=argparse.ArgumentParser();parser.add_argument('--offered-best-effort',action='store_true');parser.add_argument('--ordered',action='store_true');args=parser.parse_args()
ROOT=pathlib.Path(__file__).resolve().parents[1];out=ROOT/('evidence/discovery-order-incompatible' if args.offered_best_effort else 'evidence/discovery-order-ordered' if args.ordered else 'evidence/discovery-order');out.mkdir(parents=True,exist_ok=True);source=out/'source';source.mkdir(exist_ok=True)
(source/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.16)
project(multipath_discovery_order)
set(CMAKE_CXX_STANDARD 17)
find_package(ament_cmake REQUIRED)
find_package(zenoh_cpp_vendor REQUIRED)
add_executable(discovery_order "'''+str(ROOT/'tests/discovery_order.cpp')+'''")
target_include_directories(discovery_order BEFORE PRIVATE "'''+str(ROOT/'install/rmw_multipath_cpp/include/zenohc_guard')+'''")
target_link_libraries(discovery_order zenohcxx::zenohc)
''')
subprocess.run(['cmake','-S',str(source),'-B',str(out/'build')],check=True,stdout=subprocess.DEVNULL)
subprocess.run(['cmake','--build',str(out/'build'),'-j2'],check=True,stdout=subprocess.DEVNULL)
env=dict(os.environ,RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='196',ZENOH_ROUTER_CHECK_ATTEMPTS='-1')
for key in ('RMW_MULTIPATH_POLICY_FILE','RMW_MULTIPATH_TELEMETRY_SOCKET','ZENOH_CONFIG_OVERRIDE'):env.pop(key,None);os.environ.pop(key,None)
os.environ.update(RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='196')
with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
scouting=dict(multicast=dict(enabled=False),gossip=dict(enabled=False));router=dict(mode='router',listen=dict(endpoints=[f'tcp/127.0.0.1:{port}']),scouting=scouting)
(out/'router.json').write_text(json.dumps(router));(out/'session.json').write_text(json.dumps(dict(mode='client',connect=dict(endpoints=[f'tcp/127.0.0.1:{port}']),listen=dict(endpoints=[]),scouting=scouting)))
env.update(ZENOH_ROUTER_CONFIG_URI=str(out/'router.json'),ZENOH_SESSION_CONFIG_URI=str(out/'session.json'));os.environ['ZENOH_SESSION_CONFIG_URI']=env['ZENOH_SESSION_CONFIG_URI']
children=[];streams=[];report=dict(scope='Real RMW subscription, one serialized ROS message and its actual GID before MP discovery, raw official-format Zenoh sender without a history cache or republish.')
def spawn(name,argv,**kw):
 f=(out/(name+'.log')).open('w');streams.append(f);c=subprocess.Popen(argv,env=env,stderr=f,stdout=f,start_new_session=True,**kw);children.append(c);return c
try:
 router=spawn('router',['ros2','run','rmw_multipath_cpp','rmw_zenohd']);time.sleep(.6)
 pub_command=['ros2','run','demo_nodes_cpp','talker']
 if args.offered_best_effort:
  pub_command=[sys.executable,'-c',"import rclpy;from rclpy.node import Node;from rclpy.qos import QoSProfile,ReliabilityPolicy;from std_msgs.msg import String;rclpy.init();n=Node('talker');p=n.create_publisher(String,'/chatter',QoSProfile(depth=7,reliability=ReliabilityPolicy.BEST_EFFORT));rclpy.spin(n)"]
 talker=spawn('talker',pub_command);time.sleep(.5)
 r=subprocess.run(['ros2','run','rmw_multipath_cpp','multipath_key_probe',str(out/'session.json'),'@ros2_lv/196/**'],env=env,text=True,capture_output=True,timeout=8)
 keys=[x for x in r.stdout.splitlines() if x.startswith('@ros2_lv/')];(out/'captured-keys.txt').write_text('\n'.join(keys)+'\n')
 nn=next(k for k in keys if '/NN/' in k and k.endswith('/talker'))
 import rclpy
 from rclpy.node import Node
 from rclpy.serialization import serialize_message
 from std_msgs.msg import String
 rclpy.init();observer=Node('discovery_order_observer',enable_rosout=False,start_parameter_services=False)
 deadline=time.monotonic()+5
 while not observer.get_publishers_info_by_topic('/chatter') and time.monotonic()<deadline:rclpy.spin_once(observer,timeout_sec=.05)
 gid=bytes(observer.get_publishers_info_by_topic('/chatter')[0].endpoint_gid[:16]).hex()
 (out/'payload.cdr').write_bytes(serialize_message(String(data='exactly one sample before metadata')))
 if args.ordered:(out/'payload2.cdr').write_bytes(serialize_message(String(data='second after metadata')))
 mp=next(k for k in keys if '/MP/' in k and '/%chatter/' in k)
 os.killpg(talker.pid,signal.SIGINT);talker.wait(timeout=5)
 def wait(predicate):
  until=time.monotonic()+5
  while time.monotonic()<until:
   rclpy.spin_once(observer,timeout_sec=.05)
   if predicate():return
  raise AssertionError('data/discovery did not converge')
 pub=lambda:len(observer.get_publishers_info_by_topic('/chatter'))
 wait(lambda:pub()==0)
 received=[]
 sub=observer.create_subscription(String,'/chatter',lambda m:received.append(m.data),10)
 # Use the actual type hash from the captured MP token, including its escaping.
 topic_key='196/chatter/std_msgs::msg::dds_::String_/'+mp.split('/')[-2]
 log=(out/'replayer.log').open('w');streams.append(log)
 replay=subprocess.Popen([str(out/'build/discovery_order'),str(out/'session.json'),mp,topic_key,str(out/'payload.cdr'),gid]+([str(out/'payload2.cdr')] if args.ordered else []),env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,text=True,start_new_session=True);children.append(replay)
 assert replay.stdout.readline().strip()=='READY'
 replay.stdin.write('send data\n');replay.stdin.flush();assert replay.stdout.readline().strip()=='DATA_SENT'
 until=time.monotonic()+.5
 while time.monotonic()<until:rclpy.spin_once(observer,timeout_sec=.05)
 assert received==[],received
 replay.stdin.write('send metadata\n');replay.stdin.flush();assert replay.stdout.readline().strip()=='METADATA_SENT'
 wait(lambda:pub()==1)
 if args.offered_best_effort:
  until=time.monotonic()+2
  while time.monotonic()<until:rclpy.spin_once(observer,timeout_sec=.05)
  assert received==[],received
 else:
  expected=['exactly one sample before metadata']+(['second after metadata'] if args.ordered else [])
  wait(lambda:len(received)==len(expected))
  assert received==expected,received
 replay.stdin.write('finish\n');replay.stdin.flush();replay.wait(timeout=3)
 observer.destroy_node();rclpy.shutdown();report.update(status='PASS',one_shot_delivery_after_delayed_discovery=not args.offered_best_effort,incompatible_one_shot_dropped=args.offered_best_effort,ordered_delivery=args.ordered,republished=False)
except Exception as e:report.update(status='FAIL',error=str(e))
finally:
 for c in reversed(children):
  if c.poll() is None:
   os.killpg(c.pid,signal.SIGINT)
   try:c.wait(timeout=5)
   except subprocess.TimeoutExpired:os.killpg(c.pid,signal.SIGKILL);c.wait()
 for f in streams:f.close()
 (out/'report.json').write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2))
raise SystemExit(report['status']!='PASS')
