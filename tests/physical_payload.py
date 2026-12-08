#!/usr/bin/env python3
"""Verified echo with reconnects; never sends a machinery command."""
import argparse,json,pathlib,socket,time
p=argparse.ArgumentParser();p.add_argument('role',choices=['server','client']);p.add_argument('--address',required=True);p.add_argument('--port',type=int,default=29876);p.add_argument('--seconds',type=float,default=75);p.add_argument('--output',type=pathlib.Path,required=True);p.add_argument('--mptcp',action='store_true');a=p.parse_args()
protocol=socket.IPPROTO_MPTCP if a.mptcp else socket.IPPROTO_TCP
end=time.monotonic()+a.seconds;report=dict(role=a.role,transport='mptcp' if a.mptcp else 'tcp',bytes=0,connections=0,disconnects=0,windows=[],verified=True);next_save=0;count=0;window=time.monotonic();s=None
payload=bytes(range(256))*256
try:
 if a.role=='server':
  listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM,protocol);listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);listener.bind((a.address,a.port));listener.listen(4);listener.settimeout(1)
 while time.monotonic()<end:
  try:
   if s is None:
    if a.role=='server':s=listener.accept()[0]
    else:s=socket.socket(socket.AF_INET,socket.SOCK_STREAM,protocol);s.settimeout(2);s.connect((a.address,a.port))
    s.settimeout(3);report['connections']+=1
   if a.role=='server':
    data=s.recv(65536)
    if not data:raise ConnectionError('closed')
    s.sendall(data);size=len(data)
   else:
    s.sendall(payload);data=b''
    while len(data)<len(payload):
     part=s.recv(len(payload)-len(data))
     if not part:raise ConnectionError('closed')
     data+=part
    if data!=payload:raise AssertionError('payload corruption')
    size=len(data)
   count+=size;report['bytes']+=size
  except (OSError,ConnectionError):
   if s:s.close()
   s=None;report['disconnects']+=1;time.sleep(.05)
  now=time.monotonic()
  if now-window>=1:
   report['windows'].append(dict(wall_time=time.time(),bytes=count,seconds=now-window));window=now;count=0
   temporary=a.output.with_suffix('.tmp');temporary.write_text(json.dumps(report));temporary.replace(a.output)
 report['status']='PASS' if report['bytes']>65536 else 'FAIL'
except KeyboardInterrupt:report['status']='PASS' if report['bytes']>65536 else 'FAIL'
except Exception as e:report.update(status='FAIL',error=str(e),verified=False)
finally:
 if s:s.close()
 if a.role=='server' and 'listener' in locals():listener.close()
 a.output.write_text(json.dumps(report,indent=2))
