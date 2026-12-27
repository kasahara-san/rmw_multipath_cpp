#!/usr/bin/env python3
"""Run the bounded four-transport physical comparison and always restore state."""
import argparse
import getpass
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import time

ROOT=Path(__file__).resolve().parents[1]
KEY=ROOT/'state/secrets/letnote_ed25519'
PEER='192.168.50.10'
SSH=['ssh','-o','BatchMode=yes','-o','ConnectTimeout=5','-o','StrictHostKeyChecking=no',
     '-o','UserKnownHostsFile=/dev/null','-i',str(KEY),f'common@{PEER}']
SCP=['scp','-q','-o','StrictHostKeyChecking=no','-o','UserKnownHostsFile=/dev/null','-i',str(KEY)]
# Path of this repository on the robot PC (default: the same path as here).
REMOTE_ROOT=os.environ.get('RMW_MULTIPATH_REMOTE_ROOT',str(Path(__file__).resolve().parents[1]))
REMOTE_TOOL=REMOTE_ROOT+'/bringup/network-impair.py'
REMOTE_CONFIG=REMOTE_ROOT+'/tests/fixtures/performance-evaluation-paths.json'
REMOTE_STATE='/run/rmw-multipath-performance-netem/state.json'
OUT=ROOT/'evidence/performance-evaluation-20261207'
ALIASES={'wifi1':('192.168.50.20','192.168.50.10'),
         'wifi2':('192.168.51.20','192.168.51.10'),
         'rajant':('192.168.62.20','192.168.62.10')}
INTERFACE_CACHE={}


def command(argv, **kwargs):
    return subprocess.run(argv, check=True, text=True, **kwargs)


def remote(script, **kwargs):
    return command(SSH+['bash -lc '+shlex.quote(script)], **kwargs)


def sudo_remote(password,args,timeout=30):
    cmd='sudo -S -p "" '+shlex.join(['python3',REMOTE_TOOL,'--config',REMOTE_CONFIG,
                                     '--state',REMOTE_STATE]+args)
    return command(SSH+[cmd],input=password+'\n',capture_output=True,timeout=timeout)


def restore_impairment(password):
    try:
        result=sudo_remote(password,['restore'],45)
        try: changed=json.loads(result.stdout).get('changed',False)
        except (json.JSONDecodeError,AttributeError): changed=False
        if changed:
            deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                try:
                    rows=json.loads(remote(f'python3 {REMOTE_TOOL} --config {REMOTE_CONFIG} list',capture_output=True).stdout)['paths']
                    if len({row['physical_id'] for row in rows})>=3: break
                except Exception: pass
                time.sleep(1)
            else: raise TimeoutError('three authenticated paths did not recover after netem restore')
        return result
    except subprocess.CalledProcessError as error:
        if 'changed' not in (error.stdout or ''): raise


def impair(password,paths,rate=None,delay=None,jitter=None,loss=None,append=False):
    args=['apply']
    for path in paths: args += ['--path',path]
    if rate is not None: args += ['--rate-mbit',str(rate)]
    if delay is not None: args += ['--delay-ms',str(delay)]
    if jitter is not None: args += ['--jitter-ms',str(jitter)]
    if loss is not None: args += ['--loss-percent',str(loss)]
    if append: args += ['--append']
    last=None
    for attempt in range(6):
        try: return sudo_remote(password,args,45)
        except subprocess.CalledProcessError as error:
            last=error
            # OMR inventories are intentionally short-lived. Retry a bounded
            # safety rejection rather than bypassing authentication checks.
            if attempt==5: raise RuntimeError('netem apply failed: '+(error.stdout or error.stderr or str(error)))
            time.sleep(1)
    raise last


def scheduled_outage(password,delay=8,duration=12):
    # Keep one privileged SSH process alive. Its path is intentionally cut,
    # but the remote shell restores netem before SSH is allowed to return.
    apply=shlex.join(['python3',REMOTE_TOOL,'--config',REMOTE_CONFIG,'--state',REMOTE_STATE,
                      'apply','--path','wifi1','--loss-percent','100','--append'])
    restore=shlex.join(['python3',REMOTE_TOOL,'--config',REMOTE_CONFIG,'--state',REMOTE_STATE,
                        'restore','--path','wifi1'])
    script=f'sleep {delay}; {apply}; sleep {duration}; {restore}'
    return subprocess.Popen(SSH+['sudo -S -p "" bash -lc '+shlex.quote(script)],
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)


def switch(mode):
    local=OUT/'configs'/f'{mode}-control.json5'; remote_file=f'{REMOTE_ROOT}/evidence/performance-evaluation-20261207/configs/{mode}-robot.json5'
    drop=Path.home()/'.config/systemd/user/rmw-multipath-router.service.d/90-performance-evaluation.conf'
    drop.parent.mkdir(parents=True,exist_ok=True)
    drop.write_text('[Service]\nEnvironment="RMW_MULTIPATH_CONFIG_FILE='+str(local)+'"\n')
    remote("mkdir -p ~/.config/systemd/user/rmw-multipath-router.service.d; printf '%s\\n' '[Service]' "+
           shlex.quote('Environment="RMW_MULTIPATH_CONFIG_FILE='+remote_file+'"')+
           " > ~/.config/systemd/user/rmw-multipath-router.service.d/90-performance-evaluation.conf; "+
           'systemctl --user daemon-reload; systemctl --user restart rmw-multipath-router.service')
    command(['systemctl','--user','daemon-reload']);command(['systemctl','--user','restart','rmw-multipath-router.service'])
    time.sleep(7)
    command(['systemctl','--user','is-active','--quiet','rmw-multipath-router.service'])
    remote('systemctl --user is-active --quiet rmw-multipath-router.service')


def restore_router():
    (Path.home()/'.config/systemd/user/rmw-multipath-router.service.d/90-performance-evaluation.conf').unlink(missing_ok=True)
    remote('rm -f ~/.config/systemd/user/rmw-multipath-router.service.d/90-performance-evaluation.conf; '
           'systemctl --user daemon-reload; systemctl --user restart rmw-multipath-router.service')
    command(['systemctl','--user','daemon-reload']);command(['systemctl','--user','restart','rmw-multipath-router.service'])
    time.sleep(7)


def interface_map(remote_side=False):
    key='robot' if remote_side else 'control'
    if key in INTERFACE_CACHE:
        return dict(INTERFACE_CACHE[key])
    tool=REMOTE_TOOL if remote_side else str(ROOT/'bringup/network-impair.py')
    config=REMOTE_CONFIG if remote_side else str(ROOT/'tests/fixtures/performance-evaluation-paths.json')
    raw=(remote(f'python3 {shlex.quote(tool)} --config {shlex.quote(config)} list',capture_output=True).stdout
         if remote_side else command(['python3',tool,'--config',config,'list'],capture_output=True).stdout)
    rows=json.loads(raw)['paths']; result={};aliases=json.loads((ROOT/'tests/fixtures/performance-evaluation-paths.json').read_text())['paths']
    for name,(control,robot) in ALIASES.items():
        address=robot if remote_side else control
        physical=set(aliases[name].get('physical_ids',[]))
        result[name]=next(row['interface'] for row in rows if row['address']==address or row['physical_id'] in physical)
    INTERFACE_CACHE[key]=dict(result)
    return result


def counters(remote_side=False):
    mapping=interface_map(remote_side);result={}
    for name,interface in mapping.items():
        script=f"cat /sys/class/net/{interface}/statistics/rx_bytes /sys/class/net/{interface}/statistics/tx_bytes"
        raw=(remote(script,capture_output=True).stdout if remote_side else command(['bash','-lc',script],capture_output=True).stdout)
        rx,tx=map(int,raw.split());result[name]={'interface':interface,'rx_bytes':rx,'tx_bytes':tx}
    return result


def counter_delta(before,after):
    return {name:{'interface':after[name]['interface'],
                  'rx_bytes':after[name]['rx_bytes']-before[name]['rx_bytes'],
                  'tx_bytes':after[name]['tx_bytes']-before[name]['tx_bytes']}
            for name in before}


def ping_paths():
    mapping=interface_map(False);result={}
    for name,(local,peer) in ALIASES.items():
        p=subprocess.run(['ping','-I',mapping[name],'-c','5','-W','1',peer],capture_output=True,text=True)
        times=[]
        for line in p.stdout.splitlines():
            if 'time=' in line:
                try: times.append(float(line.split('time=',1)[1].split()[0]))
                except ValueError: pass
        result[name]={'sent':5,'received':len(times),'loss_percent':(5-len(times))*20,
                      'rtt_ms':sum(times)/len(times) if times else None}
    return result


def direct_processes(directory):
    cfg=OUT/'configs/direct'
    local_env='source /opt/ros/humble/setup.bash; source '+shlex.quote(str(ROOT/'install/setup.bash'))+'; '
    local_env+='export RMW_MULTIPATH_POLICY_FILE='+shlex.quote(str(cfg/'control-native.json'))+' ZENOH_ROUTER_CONFIG_URI='+shlex.quote(str(cfg/'control-router.json'))+' RMW_MULTIPATH_CLASS_LINKS=0; '
    lc=subprocess.Popen(['bash','-lc',local_env+'exec '+shlex.quote(str(ROOT/'install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core'))],stdout=(directory/'direct-control-router.log').open('w'),stderr=subprocess.STDOUT)
    rr='source /opt/ros/humble/setup.bash; source '+REMOTE_ROOT+'/install/setup.bash; export RMW_MULTIPATH_POLICY_FILE=/tmp/robot-native.json ZENOH_ROUTER_CONFIG_URI=/tmp/robot-router.json RMW_MULTIPATH_CLASS_LINKS=0; exec '+REMOTE_ROOT+'/install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core'
    rp=subprocess.Popen(SSH+['bash -lc '+shlex.quote(rr)],stdout=(directory/'direct-robot-router.log').open('w'),stderr=subprocess.STDOUT)
    time.sleep(3);return [lc,rp]


def node_environments(direct):
    if direct:
        cfg=OUT/'configs/direct'
        local='source /opt/ros/humble/setup.bash; source '+shlex.quote(str(ROOT/'install/setup.bash'))+'; export RMW_IMPLEMENTATION=rmw_multipath_cpp ROS_DOMAIN_ID=252 RMW_MULTIPATH_POLICY_FILE='+shlex.quote(str(cfg/'control-native.json'))+' ZENOH_SESSION_CONFIG_URI='+shlex.quote(str(cfg/'control-session.json'))+'; '
        robot='source /opt/ros/humble/setup.bash; source '+REMOTE_ROOT+'/install/setup.bash; export RMW_IMPLEMENTATION=rmw_multipath_cpp ROS_DOMAIN_ID=253 RMW_MULTIPATH_POLICY_FILE=/tmp/robot-native.json ZENOH_SESSION_CONFIG_URI=/tmp/robot-session.json; '
    else:
        local='source /opt/ros/humble/setup.bash; source '+shlex.quote(str(ROOT/'install/setup.bash'))+'; source /run/user/1000/rmw_multipath/current/env.bash; '
        robot='source /opt/ros/humble/setup.bash; source '+REMOTE_ROOT+'/install/setup.bash; source /run/user/1000/rmw_multipath/current/env.bash; '
    return local,robot


def trial(password,mode,condition,seconds=20):
    direct=mode=='tcp_direct';directory=OUT/'raw'/mode/condition;directory.mkdir(parents=True,exist_ok=True)
    restore_impairment(password)
    if mode=='quic_single' and condition!='outage':
        impair(password,['wifi2','rajant'],loss=100)
    if condition=='congestion': impair(password,['wifi1'],rate=10,append=(mode=='quic_single'))
    elif condition=='degraded': impair(password,['wifi1'],delay=100,jitter=20,loss=20,append=(mode=='quic_single'))
    elif condition=='outage' and mode=='quic_single': impair(password,['wifi2','rajant'],loss=100)
    before_local=counters(False);before_remote=counters(True);rtt=ping_paths();routers=[]
    if direct: routers=direct_processes(directory)
    local_env,robot_env=node_environments(direct);remote_output=f'/tmp/performance-{mode}-{condition}.json'
    server_seconds=seconds+30
    server_cmd=robot_env+'python3 '+REMOTE_ROOT+'/tests/performance_peer.py server --seconds '+str(server_seconds)+' --payload-bytes 50000 --hz 50 --rpc-period 2 --timeout 10 --output '+remote_output
    sf=(directory/'server.log').open('w');server=subprocess.Popen(SSH+['bash -lc '+shlex.quote(server_cmd)],stdout=sf,stderr=subprocess.STDOUT)
    time.sleep(4)
    outage=None
    if condition=='outage':
        outage=scheduled_outage(password);outage.stdin.write(password+'\n');outage.stdin.flush();outage.stdin.close()
    client_cmd=local_env+'python3 '+shlex.quote(str(ROOT/'tests/performance_peer.py'))+' client --seconds '+str(seconds)+' --payload-bytes 50000 --hz 50 --rpc-period 2 --timeout 10 --output '+shlex.quote(str(directory/'client.json'))
    started=time.time();client=subprocess.run(['bash','-lc',client_cmd],stdout=(directory/'client.log').open('w'),stderr=subprocess.STDOUT,timeout=seconds+50);ended=time.time()
    if outage:
        outage.wait(timeout=35)
        (directory/'outage-helper.stdout').write_text(outage.stdout.read())
        (directory/'outage-helper.stderr').write_text(outage.stderr.read())
    server.wait(timeout=30);sf.close()
    command(SCP+[f'common@{PEER}:{remote_output}',str(directory/'server.json')])
    for process in routers:
        process.send_signal(signal.SIGINT)
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired: process.kill();process.wait()
    after_local=counters(False);after_remote=counters(True)
    restore_impairment(password)
    client_data=json.loads((directory/'client.json').read_text());server_data=json.loads((directory/'server.json').read_text())
    report={'schema_version':1,'status':'PASS' if client_data.get('status')=='PASS' and server_data.get('status')=='PASS' else 'FAIL',
            'mode':mode,'condition':condition,'started_at':started,'ended_at':ended,
            'offered_load_mbps_target':20,'impairment_direction':'robot_to_control_egress_only',
            'impairment':({'rate_mbit':10} if condition=='congestion' else
                          {'delay_ms':100,'jitter_ms':20,'loss_percent':20} if condition=='degraded' else
                          {'loss_percent':100,'start_second':8,'duration_seconds':12} if condition=='outage' else None),
            'single_path_isolation':(['wifi2','rajant'] if mode=='quic_single' else []),
            'rtt_before':rtt,'client':client_data,'server':server_data,
            'nic_bytes':{'control':counter_delta(before_local,after_local),'robot':counter_delta(before_remote,after_remote)}}
    (directory/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(mode,condition,report['status'],round(client_data.get('goodput_mbps',0),3),flush=True)
    return report


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--seconds',type=int,default=20);parser.add_argument('--resume',action='store_true');args=parser.parse_args()
    password=getpass.getpass('Evaluation sudo password: ');summary={'status':'FAIL','trials':{}}
    try:
        restore_impairment(password);interface_map(False);interface_map(True);switch('mpquic')
        for mode in ('mpquic','quic_single'):
            summary['trials'][mode]={}
            for condition in ('normal','congestion','degraded','outage'):
                existing=OUT/'raw'/mode/condition/'report.json'
                if args.resume and existing.exists():
                    summary['trials'][mode][condition]=json.loads(existing.read_text());print(mode,condition,'REUSED',flush=True)
                else: summary['trials'][mode][condition]=trial(password,mode,condition,args.seconds)
        switch('mptcp');summary['trials']['mptcp']={}
        for condition in ('normal','congestion','degraded','outage'):
            existing=OUT/'raw/mptcp'/condition/'report.json'
            if args.resume and existing.exists():
                summary['trials']['mptcp'][condition]=json.loads(existing.read_text());print('mptcp',condition,'REUSED',flush=True)
            else: summary['trials']['mptcp'][condition]=trial(password,'mptcp',condition,args.seconds)
        summary['trials']['tcp_direct']={}
        for condition in ('normal','congestion','degraded','outage'):
            existing=OUT/'raw/tcp_direct'/condition/'report.json'
            if args.resume and existing.exists():
                summary['trials']['tcp_direct'][condition]=json.loads(existing.read_text());print('tcp_direct',condition,'REUSED',flush=True)
            else: summary['trials']['tcp_direct'][condition]=trial(password,'tcp_direct',condition,args.seconds)
        summary['status']='PASS' if all(row['status']=='PASS' for mode in summary['trials'].values() for row in mode.values()) else 'PARTIAL'
    except Exception as error:
        summary['error']=type(error).__name__+': '+str(error)
    finally:
        try: restore_impairment(password)
        except Exception as error: summary['impairment_restore_error']=str(error)
        try: restore_router()
        except Exception as error: summary['router_restore_error']=str(error)
        (OUT/'matrix-raw.json').write_text(json.dumps(summary,indent=2)+'\n')
        print(json.dumps({'status':summary['status'],'error':summary.get('error')}))
    return int(summary['status']=='FAIL')


if __name__=='__main__':raise SystemExit(main())
