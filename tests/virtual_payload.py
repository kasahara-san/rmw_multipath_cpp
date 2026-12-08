#!/usr/bin/env python3
"""Deterministic byte-for-byte echo payload for isolated network tests."""
import argparse,json,pathlib,socket,time
p=argparse.ArgumentParser();p.add_argument('role',choices=['server','client']);p.add_argument('--address',required=True);p.add_argument('--mptcp',action='store_true');p.add_argument('--output',type=pathlib.Path,required=True);p.add_argument('--seconds',type=float,default=60);a=p.parse_args()
proto=getattr(socket,'IPPROTO_MPTCP',262) if a.mptcp else socket.IPPROTO_TCP
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM,proto);s.settimeout(35);s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
report={'started_unix':time.time(),'bytes':0,'windows':[],'socket_protocol':'MPTCP' if a.mptcp else 'TCP'}
try:
 if a.role=='server':
  s.bind((a.address,29876));s.listen(4);listener=s;s,_=listener.accept();s.settimeout(35)
  while True:
   data=s.recv(65536)
   if not data:break
   s.sendall(data);report['bytes']+=len(data)
 else:
  s.connect((a.address,29876));data=bytes(range(256))*256;end=time.monotonic()+a.seconds;window=time.monotonic();count=0
  while time.monotonic()<end:
   s.sendall(data);received=b''
   while len(received)<len(data):
    part=s.recv(len(data)-len(received))
    if not part:raise RuntimeError('echo connection closed')
    received+=part
   if received!=data:raise RuntimeError('payload corruption')
   report['bytes']+=len(data);count+=len(data);now=time.monotonic()
   if now-window>=1:
    report['windows'].append({'wall_time':time.time(),'bytes':count,'seconds':now-window,'goodput_mbps':count*8/(now-window)/1e6});window=now;count=0
   a.output.write_text(json.dumps(report,indent=2))
 report['status']='PASS'
except Exception as e:report.update(status='FAIL',error=str(e))
finally:s.close();report['finished_unix']=time.time();a.output.write_text(json.dumps(report,indent=2));print(json.dumps({k:v for k,v in report.items() if k!='windows'}))
