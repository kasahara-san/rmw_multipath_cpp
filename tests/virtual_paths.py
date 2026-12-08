#!/usr/bin/env python3
"""Real kernel MPTCP or MQVPN across two isolated virtual underlays.

This proves software behavior in namespaces, never two physical cables/OMR.
Only VPN/network helpers run as root. Payload applications run as --user.
"""
import argparse,json,os,pathlib,subprocess,time,signal,pwd,secrets,tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1]
def main():
 p=argparse.ArgumentParser();p.add_argument('--mode',choices=['mptcp','mpquic'],required=True);p.add_argument('--user',required=True);a=p.parse_args();assert os.geteuid()==0
 out=ROOT/'evidence/virtual-paths'/a.mode;out.mkdir(parents=True,exist_ok=True);uid=pwd.getpwnam(a.user).pw_uid;os.chown(out,uid,uid)
 names=['mpath-test-c','mpath-test-s'];created=[];children=[];logs=[];report=dict(mode=a.mode,scope='Two isolated Linux veth underlays. Not physical cables; raw kernel MPTCP is not the OpenMPTCProuter deployment.',phases=[])
 def run(args,check=True):
  result=subprocess.run(args,capture_output=True,text=True,timeout=15)
  if check and result.returncode:raise RuntimeError('command failed: '+str(args)+': '+result.stderr.strip())
  return result
 def ns(n,*args,check=True):return run(['ip','netns','exec',names[n],*args],check)
 def spawn(n,tag,args,ordinary=False,env=None):
  stream=(out/(tag+'.log')).open('w');logs.append(stream)
  argv=['ip','netns','exec',names[n]]+(['runuser','-u',a.user,'--'] if ordinary else [])+args
  proc=subprocess.Popen(argv,stdout=stream,stderr=subprocess.STDOUT,start_new_session=True,env=env);children.append(proc);return proc
 def up(i):
  ns(0,'ip','link','set',f'mpc{i}','up')
  if a.mode=='mpquic':
   # Link-down removes static nexthop routes. A real NetworkManager/DHCP or
   # the network-management daemon reinstalls these before native VPN re-add.
   ns(0,'ip','route','replace','10.227.9.1/32','via',f'10.227.{i}.2','dev',f'mpc{i}','metric',str(100*i))
   ns(0,'ip','route','replace','10.227.9.1/32','via',f'10.227.{i}.2','dev',f'mpc{i}','table',str(100+i))
 def sample(label):
  rows=[]
  for n in range(2):rows.append(json.loads(ns(n,'ip','-s','-j','link').stdout))
  diagnostics=[ns(0,'ip','-4','route','get','fibmatch','10.227.9.1','oif',d,check=False) for d in ('mpc1','mpc2')]
  report['phases'].append(dict(fib_routes=[p.stdout+p.stderr for p in diagnostics],rules=ns(0,'ip','rule').stdout,routes=ns(0,'ip','route','show','table','all').stdout,name=label,wall=time.time(),links=rows,mptcp=ns(0,'ss','-Mnti').stdout))
 try:
  existing=run(['ip','netns','list']).stdout
  if any(name in existing for name in names):raise RuntimeError('test namespace already exists; refusing to replace it')
  for name in names:
   run(['ip','netns','add',name]);created.append(name)
  for n in range(2):ns(n,'ip','link','set','lo','up')
  for n in range(2):
   ns(n,'sysctl','-qw','net.ipv4.conf.all.rp_filter=0','net.ipv4.conf.default.rp_filter=0')
  for i in (1,2):
   run(['ip','link','add',f'mpc{i}','type','veth','peer','name',f'mps{i}'])
   run(['ip','link','set',f'mpc{i}','netns',names[0]]);run(['ip','link','set',f'mps{i}','netns',names[1]])
   for n,prefix,host in [(0,'mpc',1),(1,'mps',2)]:
    dev=prefix+str(i);ns(n,'ip','address','add',f'10.227.{i}.{host}/24','dev',dev);ns(n,'ip','link','set',dev,'up')
    ns(n,'sysctl','-qw',f'net.ipv4.conf.{dev}.rp_filter=0')
    ns(n,'tc','qdisc','replace','dev',dev,'root','tbf','rate','6mbit','burst','32kb','latency','80ms')
  if a.mode=='mptcp':
   ns(0,'ip','route','add','10.227.1.2/32','via','10.227.2.2','dev','mpc2','table','102')
   ns(0,'ip','rule','add','from','10.227.2.1','table','102')
   for n in range(2):
    ns(n,'sysctl','-qw','net.mptcp.enabled=1');ns(n,'ip','mptcp','limits','set','subflows','8','add_addr_accepted','8')
   address='10.227.1.2'
  else:
   ns(1,'ip','address','add','10.227.9.1/32','dev','lo')
   ns(1,'ip','address','add','10.227.9.2/32','dev','lo')
   for i in (1,2):
    ns(0,'ip','route','add','10.227.9.1/32','via',f'10.227.{i}.2','dev',f'mpc{i}','metric',str(100*i))
    ns(0,'ip','route','add','10.227.9.1/32','via',f'10.227.{i}.2','dev',f'mpc{i}','table',str(100+i))
    ns(0,'ip','rule','add','from',f'10.227.{i}.1','table',str(100+i))
    ns(0,'ip','rule','add','oif',f'mpc{i}','table',str(100+i))
   temporary=tempfile.TemporaryDirectory(prefix='multipath-virtual-tls-');secret=pathlib.Path(temporary.name)
   run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout',str(secret/'key.pem'),'-out',str(secret/'cert.pem'),'-days','1','-subj','/CN=multipath-virtual-test','-addext','subjectAltName=DNS:multipath-virtual-test'])
   psk=secrets.token_hex(32)
   common='[Multipath]\nScheduler = wlb\nCC = bbr2\n[Hybrid]\nEnabled = true\nTcp = stream\nEgressAllow = 10.227.9.2/32\n[Reorder]\nEnabled = true\n'
   server_conf='[Interface]\nListen = 0.0.0.0:29432\nSubnet = 10.230.0.0/24\nTunName = mqvtest\nMTU = 1350\n[TLS]\nCert = '+str(secret/'cert.pem')+'\nKey = '+str(secret/'key.pem')+'\n[Auth]\nKey = '+psk+'\n'+common
   client_conf='[Server]\nAddress = 10.227.9.1:29432\nInsecure = false\nServerName = multipath-virtual-test\n[Interface]\nTunName = mqvtest\nMTU = 1350\nManageRoutes = false\nKillSwitch = false\nReconnect = true\nReconnectInterval = 1\n[Auth]\nKey = '+psk+'\n'+common+'Path = mpc1\nPath = mpc2\n'
   # Paths belong in the Multipath section, not Reorder.
   client_conf=client_conf.replace('[Multipath]','[Multipath]\nPath = mpc1\nPath = mpc2').replace('Enabled = true\nPath = mpc1\nPath = mpc2\n','Enabled = true\n')
   for name,content in [('server.conf',server_conf),('client.conf',client_conf)]:
    path=secret/name;path.write_text(content);path.chmod(0o600)
   binary=os.environ.get('MQVPN_BINARY','/usr/local/libexec/rmw-multipath/mqvpn-runtime/launch')
   spawn(1,'vpn-server',[binary,'--config',str(secret/'server.conf')]);time.sleep(.5)
   env=dict(os.environ,SSL_CERT_FILE=str(secret/'cert.pem'))
   spawn(0,'vpn-client',[binary,'--config',str(secret/'client.conf')],env=env)
   deadline=time.monotonic()+15
   while 'mqvtest' not in ns(0,'ip','-j','address').stdout:
    if time.monotonic()>deadline:raise RuntimeError('MQVPN TUN did not become ready')
    time.sleep(.2)
   ns(0,'ip','route','add','10.227.9.2/32','dev','mqvtest')
   time.sleep(2);address='10.227.9.2'
   report['scope']='MQVPN 0.19.2 Hybrid QUIC stream over two isolated veth underlays; not two physical cables. TLS verified with ephemeral test CA.' 
  server=spawn(1,'server',['python3',str(ROOT/'tests/virtual_payload.py'),'server','--address','0.0.0.0',*(['--mptcp'] if a.mode=='mptcp' else []),'--output',str(out/'server.json')],True)
  time.sleep(.3);ns(0,'ip','link','set','mpc2','down')
  client=spawn(0,'client',['python3',str(ROOT/'tests/virtual_payload.py'),'client','--address',address,*(['--mptcp'] if a.mode=='mptcp' else []),'--seconds','43','--output',str(out/'client.json')],True)
  time.sleep(6);sample('single_path');up(2)
  if a.mode=='mptcp':
   ns(0,'ip','mptcp','endpoint','add','10.227.2.1','dev','mpc2','id','2','subflow')
   ns(1,'ip','mptcp','endpoint','add','10.227.2.2','dev','mps2','id','2','signal')
  time.sleep(8);sample('two_paths');ns(0,'ip','link','set','mpc1','down')
  time.sleep(6);sample('first_path_down');up(1)
  time.sleep(5);sample('first_path_restored')
  if client.poll() is not None:raise RuntimeError('verified TCP flow ended before the complete outage')
  ns(0,'ip','link','set','mpc1','down');ns(0,'ip','link','set','mpc2','down');time.sleep(2);sample('all_paths_down')
  up(1);up(2);time.sleep(9);sample('all_paths_restored')
  if a.mode=='mpquic':
   deadline=time.monotonic()+45
   while 'mqvtest' not in ns(0,'ip','-j','address').stdout:
    if time.monotonic()>deadline:raise RuntimeError('VPN did not recreate its TUN after complete outage')
    time.sleep(.5)
   ns(0,'ip','route','replace','10.227.9.2/32','dev','mqvtest')
   for proc in (client,server):
    if proc.poll() is None:os.killpg(proc.pid,signal.SIGTERM)
    proc.wait(timeout=3)
   recovery_server=spawn(1,'recovery-server',['python3',str(ROOT/'tests/virtual_payload.py'),'server','--address','0.0.0.0','--output',str(out/'recovery-server.json')],True)
   time.sleep(.3)
   recovery=spawn(0,'recovery-client',['python3',str(ROOT/'tests/virtual_payload.py'),'client','--address',address,'--seconds','8','--output',str(out/'recovery-client.json')],True)
   recovery.wait(timeout=45)
   report['recovery_payload']=json.loads((out/'recovery-client.json').read_text())
  else:client.wait(timeout=40);server.wait(timeout=10)
  result=json.loads((out/'client.json').read_text());report['payload']=result
  before,after=report['phases'][0]['links'][0],report['phases'][1]['links'][0]
  counters=lambda links:{x['ifname']:x['stats64']['tx']['bytes'] for x in links}
  one,two=counters(before),counters(after);delta={d:two[d]-one[d] for d in ('mpc1','mpc2')};report['two_path_tx_byte_delta']=delta
  phases=report['phases']
  progress=lambda start,end:sum(w['bytes'] for w in result['windows'] if start<=w['wall_time']<=end)
  report['verified_echo_bytes_during_first_path_loss']=progress(phases[1]['wall'],phases[2]['wall'])
  normal_ok=result.get('status')=='PASS' or a.mode=='mpquic'
  recovery_ok=a.mode!='mpquic' or report['recovery_payload']['status']=='PASS'
  report['all_paths_loss_note']='MQVPN may reset existing Hybrid TCP flows when its QUIC session closes; recovery is checked with a new verified flow.' if a.mode=='mpquic' else 'Original kernel MPTCP socket retained.'
  report['status']='PASS' if normal_ok and recovery_ok and all(v>65536 for v in delta.values()) and report['verified_echo_bytes_during_first_path_loss']>65536 else 'FAIL'
 except Exception as e:report.update(status='FAIL',error=str(e))
 finally:
  for proc in children:
   if proc.poll() is None:os.killpg(proc.pid,signal.SIGTERM)
  for stream in logs:stream.close()
  for name in created:run(['ip','netns','delete',name],False)
  if 'temporary' in locals():temporary.cleanup()
  (out/'report.json').write_text(json.dumps(report,indent=2));print(json.dumps({k:v for k,v in report.items() if k not in ('phases','payload')},indent=2),flush=True)
 return int(report['status']!='PASS')
if __name__=='__main__':raise SystemExit(main())
