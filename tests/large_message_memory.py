#!/usr/bin/env python3
"""Real reliable/transient-local large-message memory retention regression."""
import argparse,array,json,os,pathlib,signal,socket,subprocess,sys,time
ROOT=pathlib.Path(__file__).resolve().parents[1]
p=argparse.ArgumentParser();p.add_argument('--role',choices=['publish','receive']);p.add_argument('--output',type=pathlib.Path);p.add_argument('--shared-memory',action='store_true');a=p.parse_args()
if a.role:
 import rclpy
 from rclpy.node import Node
 from rclpy.qos import QoSProfile,ReliabilityPolicy,DurabilityPolicy
 from std_msgs.msg import UInt8MultiArray
 rclpy.init();n=Node('large_memory_'+a.role);q=QoSProfile(depth=1,reliability=ReliabilityPolicy.RELIABLE,durability=DurabilityPolicy.TRANSIENT_LOCAL)
 if a.role=='publish':
  pub=n.create_publisher(UInt8MultiArray,'/large_memory/data',q);m=UInt8MultiArray();m.data=array.array('B',b'x'*(25*1024*1024));end=time.monotonic()+50
  while time.monotonic()<end:pub.publish(m);rclpy.spin_once(n,timeout_sec=.3)
 else:
  count=[0];rss=[]
  def receive(m):count[0]+=1
  sub=n.create_subscription(UInt8MultiArray,'/large_memory/data',receive,q);end=time.monotonic()+45;next_sample=time.monotonic()
  while time.monotonic()<end:
   rclpy.spin_once(n,timeout_sec=.1)
   if time.monotonic()>=next_sample:
    value=int(next(l.split()[1] for l in pathlib.Path('/proc/self/status').read_text().splitlines() if l.startswith('VmRSS:')))
    rss.append(dict(at=time.time(),rss_kib=value,received=count[0]));a.output.write_text(json.dumps(dict(samples=rss,count=count[0]),indent=2));next_sample=time.monotonic()+1
 n.destroy_node();rclpy.shutdown()
else:
 out=a.output or ROOT/('evidence/large-memory-shm' if a.shared_memory else 'evidence/large-memory');out.mkdir(exist_ok=True);children=[];streams=[]
 with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
 base=dict(mode='router',listen=dict(endpoints=[f'tcp/127.0.0.1:{port}']),scouting=dict(multicast=dict(enabled=False),gossip=dict(enabled=False)))
 if a.shared_memory:base['transport']=dict(shared_memory=dict(enabled=True,transport_optimization=dict(enabled=True,pool_size=256*1024*1024,message_size_threshold=65536)))
 (out/'router.json').write_text(json.dumps(base));(out/'session.json').write_text(json.dumps(dict(mode='client',connect=dict(endpoints=[f'tcp/127.0.0.1:{port}']),listen=dict(endpoints=[]),scouting=base['scouting'],**({'transport':base['transport']} if a.shared_memory else {}))))
 env=dict(os.environ,RMW_IMPLEMENTATION='rmw_multipath_cpp',ROS_DOMAIN_ID='194',ZENOH_ROUTER_CONFIG_URI=str((out/'router.json').resolve()),ZENOH_SESSION_CONFIG_URI=str((out/'session.json').resolve()),ZENOH_ROUTER_CHECK_ATTEMPTS='-1')
 for k in ['RMW_MULTIPATH_POLICY_FILE','RMW_MULTIPATH_TELEMETRY_SOCKET','ZENOH_CONFIG_OVERRIDE']:env.pop(k,None)
 def spawn(name,args):
  f=(out/(name+'.log')).open('w');streams.append(f);c=subprocess.Popen(args,env=env,stdout=f,stderr=subprocess.STDOUT,start_new_session=True);children.append(c);return c
 try:
  spawn('router',['ros2','run','rmw_multipath_cpp','rmw_zenohd']);time.sleep(1)
  receive=spawn('receive',[sys.executable,__file__,'--role','receive','--output',str(out/'receive.json')]);time.sleep(1);spawn('publish',[sys.executable,__file__,'--role','publish']);receive.wait(timeout=60)
  d=json.loads((out/'receive.json').read_text());samples=d['samples'];growth=samples[-1]['rss_kib']-samples[min(10,len(samples)-1)]['rss_kib'];d.update(growth_after_warmup_kib=growth,scope='25 MiB ROS messages, reliable/transient-local, KEEP_LAST=1, one native local router; no simulator',status='PASS' if receive.returncode==0 and d['count']>=50 and growth<200*1024 else 'FAIL');(out/'report.json').write_text(json.dumps(d,indent=2));print(d['status'],d['count'],growth,flush=True)
 finally:
  for c in reversed(children):
   if c.poll() is None:
    os.killpg(c.pid,signal.SIGINT)
    try:c.wait(timeout=3)
    except subprocess.TimeoutExpired:os.killpg(c.pid,signal.SIGKILL);c.wait()
  for f in streams:f.close()
