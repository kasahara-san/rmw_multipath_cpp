#!/usr/bin/env python3
"""Own and clean up a test host's two routers and generic ROS server."""
import argparse,json,os,pathlib,subprocess,signal,time
p=argparse.ArgumentParser();p.add_argument('--config',type=pathlib.Path,required=True);p.add_argument('--seconds',type=float,default=70);a=p.parse_args();children=[]
try:
 for name in ('router.json','local-router.json'):
  env=dict(os.environ,ZENOH_ROUTER_CONFIG_URI=str(a.config/name))
  if name=='router.json':
   env.update(json.loads((a.config/'manifest.json').read_text())['wan_environment'])
   env['RMW_MULTIPATH_ROUTER_CONTROL_SOCKET']=str(a.config/'router.control')
  command=['ros2','run','rmw_multipath_cpp','rmw_zenohd']
  if name=='router.json' and os.environ.get('RMW_MULTIPATH_TEST_MPTCPIZE')=='1':
   command=['mptcpize','run']+command
  children.append(subprocess.Popen(command,env=env,start_new_session=True));time.sleep(.4)
 env=dict(os.environ,ZENOH_ROUTER_CONFIG_URI=str(a.config/'local-router.json'))
 children.append(subprocess.Popen(['python3',str(pathlib.Path(__file__).with_name('rmw_peer.py')),'server','--output',str(a.config/'server.json')],env=env,start_new_session=True))
 time.sleep(a.seconds)
except KeyboardInterrupt:pass
finally:
 for child in reversed(children):
  if child.poll() is None:
   os.killpg(child.pid,signal.SIGINT)
   try:child.wait(timeout=3)
   except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);child.wait()
