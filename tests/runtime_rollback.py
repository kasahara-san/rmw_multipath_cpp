#!/usr/bin/env python3
"""Inject apply faults after real tc/systemd mutations and verify actual restoration."""
import json,os,pathlib,subprocess,sys,tempfile
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'control'))
from multipath import qos
from multipath.backend import Backend

def main():
 assert os.geteuid()==0
 out=ROOT/'evidence/runtime-rollback';out.mkdir(exist_ok=True);report=dict(scope='Real isolated kernel qdiscs/filters and a temporary real systemd service; deliberate single-command apply faults.')
 ns='mpath-rollback';created=False;unit='multipath-rollback-probe.service';unitpath=pathlib.Path('/run/systemd/system')/unit
 real_run=subprocess.run
 def run(argv,**kw):return real_run(argv,capture_output=True,text=True,check=True,timeout=20,**kw)
 try:
  if ns in run(['ip','netns','list']).stdout:raise RuntimeError('test namespace already exists')
  run(['ip','netns','add',ns]);created=True
  run(['ip','-n',ns,'link','add','rba','type','veth','peer','name','rbb'])
  for dev in ('rba','rbb'):
   run(['ip','-n',ns,'link','set',dev,'up'])
   run(['ip','netns','exec',ns,'tc','qdisc','replace','dev',dev,'root','fq_codel','target','11ms','interval','200ms','flows','2048','noecn'])
  # Execute the actual transaction code inside the namespace, retaining its normal
  # subprocess calls except one explicit failing tc command after mutation.
  script=r'''
import json,pathlib,subprocess,sys
from multipath import qos
state=pathlib.Path(sys.argv[1]);real=subprocess.run
plan=dict(schema_version=1,role='control',interfaces=['rba'],cake_interfaces=['rba'],priority_control=True,bandwidth_mbps=30,classes=[dict(id='c',dscp=8,bandwidth_limit_mbps=3)])
def snapshot():
 result={}
 for dev in ('rba','rbb'):
  rows=json.loads(real(['tc','-j','qdisc','show','dev',dev],capture_output=True,text=True,check=True).stdout)
  result[dev]=[dict(kind=r['kind'],root=r.get('root',False),options=r.get('options',{})) for r in rows]
 return result
original=snapshot();qos.apply_plan(plan,state);before=snapshot();old=state.read_bytes();armed=[True]
def fault(argv,**kw):
 if armed[0] and argv[:3]==['tc','filter','replace'] and 'rbb' in argv:
  armed[0]=False;raise subprocess.CalledProcessError(1,argv,stderr='deliberate apply fault after queue replacement')
 return real(argv,**kw)
subprocess.run=fault
candidate=dict(plan,interfaces=['rbb'],cake_interfaces=['rbb'],bandwidth_mbps=7)
try:qos.apply_plan(candidate,state);raise AssertionError('fault did not occur')
except RuntimeError as e:assert 'restored' in str(e)
finally:subprocess.run=real
after=snapshot();assert before==after,(before,after)
assert state.read_bytes()==old
transaction=json.loads(state.with_suffix('.transaction.json').read_text());assert transaction['status']=='RESTORED'
released=qos.restore_baseline(state);assert snapshot()==original,(snapshot(),original)
print(json.dumps(dict(status='PASS',before=before,after=after,transaction=transaction,original_kernel_restored_on_release=True,release=released)))
'''
  with tempfile.TemporaryDirectory(prefix='multipath-rollback-') as directory:
   state=pathlib.Path(directory)
   env=dict(os.environ,PYTHONPATH=str(ROOT/'control')+':'+os.environ.get('PYTHONPATH',''))
   r=run(['ip','netns','exec',ns,'python3','-c',script,str(state/'qos.json')],env=env)
   report['qos']=json.loads(r.stdout)
   if unitpath.exists():raise RuntimeError('test service already exists')
   unitpath.write_text('[Unit]\nDescription=Temporary multipath rollback verification\n[Service]\nExecStart=/usr/bin/sleep infinity\n')
   run(['systemctl','daemon-reload']);run(['systemctl','start',unit])
   profile=dict(allowed_uids=[1000],allowed_gid=1000,allowed_interfaces=[],management_interfaces=[],state_directory=str(state/'backend'),modes=dict(tcp_single={},quic_single=dict(stop=[unit],start=['multipath-intentionally-missing.service'])))
   path=state/'profile.json';path.write_text(json.dumps(profile));path.chmod(0o600)
   backend=Backend(path)
   classes=dict(c=dict(priority=1,reliability='reliable',port=32447,dscp=46))
   request=dict(operation='apply',mode='tcp_single',site='a',classes=classes,network={})
   assert backend.apply(request)['ok']
   failure=backend.apply(dict(request,mode='quic_single'))
   assert not failure['ok'] and failure['rollback']=='RESTORED',failure
   assert run(['systemctl','is-active',unit]).stdout.strip()=='active'
   assert backend.active['mode']=='tcp_single'
   report['systemd']=dict(status='PASS',unit_active_after_failed_candidate=True,active_mode=backend.active['mode'],failure=failure)
   run(['systemctl','stop',unit]);released=backend.release()
   assert run(['systemctl','is-active',unit]).stdout.strip()=='active' and backend.active is None
   report['systemd']['original_unit_restored_on_release']=True
   report['systemd']['release']=released
  report['status']='PASS'
 except Exception as e:report.update(status='FAIL',error=str(e),stderr=getattr(e,'stderr',None))
 finally:
  if created:real_run(['ip','netns','delete',ns],capture_output=True)
  if unitpath.exists():
   real_run(['systemctl','stop',unit],capture_output=True);unitpath.unlink();real_run(['systemctl','daemon-reload'],capture_output=True)
  (out/'report.json').write_text(json.dumps(report,indent=2)+'\n');os.chown(out/'report.json',1000,1000)
  print(json.dumps(report,indent=2))
 return int(report['status']!='PASS')
if __name__=='__main__':raise SystemExit(main())
