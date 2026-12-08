#!/usr/bin/env python3
"""Real Avahi DAD, two physical-link equivalents, overlapping LL prefix, source routing."""
import json,os,pathlib,shutil,signal,subprocess,time
ROOT=pathlib.Path(__file__).resolve().parents[1]


def main():
 if os.geteuid()!=0:raise RuntimeError('run this network-only test as root')
 out=ROOT/'evidence/autoip-live';out.mkdir(parents=True,exist_ok=True,mode=0o700)
 stamp=str(os.getpid());names=['mpa'+stamp,'mpb'+stamp];children=[];streams=[];report={};interfaces={}
 def run(args,**kwargs):return subprocess.run(args,capture_output=True,text=True,check=True,timeout=8,**kwargs)
 def ns(side,args):return ['ip','netns','exec',names[side],*args]
 try:
  for name in names:run(['ip','netns','add',name])
  for path in range(2):
   a='mav'+str(path)+stamp;b='mbv'+str(path)+stamp
   run(['ip','link','add',a,'type','veth','peer','name',b])
   for side,dev in enumerate([a,b]):
    run(['ip','link','set',dev,'netns',names[side]])
    interfaces[side,path]=dev
    run(ns(side,['ip','link','set',dev,'up']))
    directory=out/('site'+str(side));directory.mkdir(exist_ok=True,mode=0o700)
    env=dict(os.environ,RMW_MULTIPATH_LL_TABLE=str(60000+path),RMW_MULTIPATH_LL_RULE_PRIORITY=str(16000+path),RMW_MULTIPATH_LL_STATE_DIRECTORY=str(directory))
    f=(out/f'autoip-{side}-{path}.log').open('w');streams.append(f)
    # Both ends deliberately start with the same candidate, so Avahi must
    # resolve a real ARP conflict rather than accepting a configured IP.
    args=['avahi-autoipd','--force-bind','--no-drop-root','--no-chroot','--start=169.254.55.'+str(55+path),'--script='+str(ROOT/'bringup/autoip-action.sh'),dev]
    children.append(subprocess.Popen(ns(side,args),env=env,stdout=f,stderr=subprocess.STDOUT,start_new_session=True))
  for side in range(2):run(ns(side,['ip','link','set','lo','up']))
  end=time.monotonic()+35;addresses={}
  while time.monotonic()<end:
   addresses={}
   for side in range(2):
    rows=json.loads(run(ns(side,['ip','-j','-4','address'])).stdout)
    addresses[side]={r['ifname']:[a['local'] for a in r.get('addr_info',[]) if a['local'].startswith('169.254.')] for r in rows if r['ifname'] in [interfaces[side,p] for p in range(2)]}
   if all(all(addresses[s].get(interfaces[s,p]) for p in range(2)) for s in range(2)):break
   time.sleep(.5)
  assert all(all(addresses[s].get(interfaces[s,p]) for p in range(2)) for s in range(2)),addresses
  probes=[]
  for path in range(2):
   a=addresses[0][interfaces[0,path]][0];b=addresses[1][interfaces[1,path]][0]
   assert a!=b,'ARP duplicate address was not resolved'
   for side,source,target in [(0,a,b),(1,b,a)]:
    route=json.loads(run(ns(side,['ip','-j','route','get',target,'from',source])).stdout)[0]
    assert route['dev']==interfaces[side,path],route
    run(ns(side,['ping','-I',source,'-c','3','-W','1',target]))
    probes.append(dict(side=side,path=path,source=source,target=target,interface=route['dev'],table=route.get('table')))
  assert all(not json.loads(run(ns(s,['ip','-j','route','show','default'])).stdout) for s in range(2))
  report=dict(status='PASS',scope='Two real Linux network namespaces, two veth links, Avahi RFC3927 ARP probing/conflict resolution. No fixed IP or DHCP server. Each namespace has overlapping 169.254/16 NICs; both directions use source rules and the intended NIC. No main default route installed.',addresses=addresses,probes=probes)
 except Exception as e:report=dict(status='FAIL',error=str(e))
 finally:
  for p in children:
   if p.poll() is None:
    os.killpg(p.pid,signal.SIGTERM)
    try:p.wait(timeout=4)
    except subprocess.TimeoutExpired:os.killpg(p.pid,signal.SIGKILL);p.wait()
  for f in streams:f.close()
  for name in names:subprocess.run(['ip','netns','del',name],capture_output=True,timeout=5)
 (out/'report.json').write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report,indent=2));return report['status']!='PASS'


if __name__=='__main__':raise SystemExit(main())
