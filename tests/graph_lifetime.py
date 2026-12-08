#!/usr/bin/env python3
"""Actual RMW graph with real Zenoh liveliness token deletion reordering."""
import json,os,pathlib,signal,socket,subprocess,time
ROOT=pathlib.Path(__file__).resolve().parents[1];out=ROOT/'evidence/graph-lifetime';out.mkdir(parents=True,exist_ok=True);source=out/'source';source.mkdir(exist_ok=True)
(source/'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.16)
project(multipath_graph_lifetime)
set(CMAKE_CXX_STANDARD 17)
find_package(ament_cmake REQUIRED)
find_package(zenoh_cpp_vendor REQUIRED)
add_executable(graph_lifetime "'''+str(ROOT/'tests/graph_lifetime.cpp')+'''")
target_include_directories(graph_lifetime BEFORE PRIVATE "'''+str(ROOT/'install/rmw_multipath_cpp/include/zenohc_guard')+'''")
target_link_libraries(graph_lifetime zenohcxx::zenohc)
''')
subprocess.run(['cmake','-S',str(source),'-B',str(out/'build')],check=True,stdout=subprocess.DEVNULL)
subprocess.run(['cmake','--build',str(out/'build'),'-j2'],check=True,stdout=subprocess.DEVNULL)
env=dict(os.environ,RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='198',ZENOH_ROUTER_CHECK_ATTEMPTS='-1')
for key in ('RMW_MULTIPATH_POLICY_FILE','RMW_MULTIPATH_TELEMETRY_SOCKET','ZENOH_CONFIG_OVERRIDE'):env.pop(key,None);os.environ.pop(key,None)
os.environ.update(RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='198')
with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
scouting=dict(multicast=dict(enabled=False),gossip=dict(enabled=False));router=dict(mode='router',listen=dict(endpoints=[f'tcp/127.0.0.1:{port}']),scouting=scouting)
(out/'router.json').write_text(json.dumps(router));(out/'session.json').write_text(json.dumps(dict(mode='client',connect=dict(endpoints=[f'tcp/127.0.0.1:{port}']),listen=dict(endpoints=[]),scouting=scouting)))
env.update(ZENOH_ROUTER_CONFIG_URI=str(out/'router.json'),ZENOH_SESSION_CONFIG_URI=str(out/'session.json'));os.environ['ZENOH_SESSION_CONFIG_URI']=env['ZENOH_SESSION_CONFIG_URI']
children=[];streams=[];report=dict(scope='A private real Zenoh router, ordinary ROS graph observer and actual upstream-format liveliness tokens captured from a C++ ROS talker. NN token removed before independently live MP token.')
def spawn(name,argv,**kw):
 f=(out/(name+'.log')).open('w');streams.append(f);c=subprocess.Popen(argv,env=env,stderr=f,stdout=f,start_new_session=True,**kw);children.append(c);return c
try:
 router=spawn('router',['ros2','run','rmw_multipath_cpp','rmw_zenohd']);time.sleep(.6)
 talker=spawn('talker',['ros2','run','demo_nodes_cpp','talker']);time.sleep(.5)
 r=subprocess.run(['ros2','run','rmw_multipath_cpp','multipath_key_probe',str(out/'session.json'),'@ros2_lv/198/**'],env=env,text=True,capture_output=True,timeout=8)
 keys=[x for x in r.stdout.splitlines() if x.startswith('@ros2_lv/')];(out/'captured-keys.txt').write_text('\n'.join(keys)+'\n')
 nn=next(k for k in keys if '/NN/' in k and k.endswith('/talker'))
 mp=next(k for k in keys if '/MP/' in k and '/%chatter/' in k)
 os.killpg(talker.pid,signal.SIGINT);talker.wait(timeout=5)
 import rclpy
 from rclpy.node import Node
 rclpy.init();observer=Node('graph_lifetime_observer',enable_rosout=False,start_parameter_services=False)
 def wait(predicate):
  until=time.monotonic()+5
  while time.monotonic()<until:
   rclpy.spin_once(observer,timeout_sec=.05)
   if predicate():return
  raise AssertionError('graph condition did not converge')
 pub=lambda:len(observer.get_publishers_info_by_topic('/chatter'))
 wait(lambda:pub()==0)
 log=(out/'replayer.log').open('w');streams.append(log)
 replay=subprocess.Popen([str(out/'build/graph_lifetime'),str(out/'session.json'),nn,mp],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=log,text=True,start_new_session=True);children.append(replay)
 assert replay.stdout.readline().strip()=='READY';wait(lambda:pub()==1)
 replay.stdin.write('remove node\n');replay.stdin.flush();assert replay.stdout.readline().strip()=='NODE_REMOVED'
 until=time.monotonic()+1
 while time.monotonic()<until:rclpy.spin_once(observer,timeout_sec=.05)
 assert pub()==1,'NN deletion erased an independently live Publisher'
 assert ('talker','/') in observer.get_node_names_and_namespaces()
 replay.stdin.write('remove publisher\n');replay.stdin.flush();assert replay.stdout.readline().strip()=='ALL_REMOVED'
 wait(lambda:pub()==0 and ('talker','/') not in observer.get_node_names_and_namespaces())
 replay.stdin.write('finish\n');replay.stdin.flush();replay.wait(timeout=3)
 observer.destroy_node();rclpy.shutdown();report.update(status='PASS',publisher_retained_after_node_token_delete=True,empty_node_removed_after_final_entity_delete=True)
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
