#!/usr/bin/env python3
"""Actual RMW subscriber shutdown under concurrent publisher discovery churn."""
import json,os,pathlib,signal,socket,subprocess,sys,time
ROOT=pathlib.Path(__file__).resolve().parents[1];out=ROOT/'evidence/shutdown-churn';out.mkdir(parents=True,exist_ok=True)
with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
scouting=dict(multicast=dict(enabled=False),gossip=dict(enabled=False))
(out/'router.json').write_text(json.dumps(dict(mode='router',listen=dict(endpoints=[f'tcp/127.0.0.1:{port}']),scouting=scouting)))
(out/'session.json').write_text(json.dumps(dict(mode='client',connect=dict(endpoints=[f'tcp/127.0.0.1:{port}']),listen=dict(endpoints=[]),scouting=scouting)))
env=dict(os.environ,RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='193',ZENOH_ROUTER_CHECK_ATTEMPTS='-1',ZENOH_ROUTER_CONFIG_URI=str(out/'router.json'),ZENOH_SESSION_CONFIG_URI=str(out/'session.json'))
for k in ['RMW_MULTIPATH_POLICY_FILE','RMW_MULTIPATH_TELEMETRY_SOCKET','ZENOH_CONFIG_OVERRIDE']:env.pop(k,None)
children=[];logs=[];report=dict(scope='Twenty independent native Python subscriber processes, C++ talker and concurrent real publisher/node creation/deletion on an isolated router. Includes actual session shutdown exit codes.',receivers=[])
def spawn(name,args):
 f=(out/(name+'.log')).open('w');logs.append(f);p=subprocess.Popen(args,env=env,stdout=f,stderr=subprocess.STDOUT,start_new_session=True);children.append(p);return p
try:
 spawn('router',['ros2','run','rmw_multipath_cpp','rmw_zenohd']);time.sleep(.6)
 spawn('talker',['ros2','run','demo_nodes_cpp','talker'])
 churn="import rclpy,time;from rclpy.node import Node;from std_msgs.msg import String;rclpy.init();end=time.monotonic()+40;i=0\nwhile time.monotonic()<end:\n n=Node('metadata_churn_'+str(i),enable_rosout=False,start_parameter_services=False);p=n.create_publisher(String,'/shutdown/churn',1);p.publish(String(data='churn'));rclpy.spin_once(n,timeout_sec=.02);n.destroy_node();i+=1\nrclpy.shutdown()\n"
 spawn('metadata-churn',[sys.executable,'-c',churn])
 for wave in range(4):
  group=[(i,spawn('receiver-'+str(i),[sys.executable,str(ROOT/'tests/rmw_peer.py'),'listen','--output',str(out/('receiver-'+str(i)+'.json'))])) for i in range(wave*5,wave*5+5)]
  for i,child in group:
   child.wait(timeout=25);d=json.loads((out/('receiver-'+str(i)+'.json')).read_text());report['receivers'].append(dict(id=i,exit_code=child.returncode,delivery_status=d.get('status')))
   if child.returncode or d.get('status')!='PASS':raise RuntimeError('Receiver delivery or shutdown failed: '+str(i))
 report['status']='PASS'
except Exception as e:report.update(status='FAIL',error=str(e))
finally:
 for child in reversed(children):
  if child.poll() is None:
   os.killpg(child.pid,signal.SIGINT)
   try:child.wait(timeout=5)
   except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);child.wait()
 for f in logs:f.close()
 (out/'report.json').write_text(json.dumps(report,indent=2)+'\n');print(report['status'],report.get('error',''))
raise SystemExit(report['status']!='PASS')
