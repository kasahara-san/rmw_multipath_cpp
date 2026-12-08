#!/usr/bin/env python3
"""All enrolled OMR guest links down/up; physical NICs and SSH stay available.

This is a QEMU virtual carrier fault on both real-LAN transport endpoints,
not a physical cable pull or a PC reboot. Pair with the ordinary ROS fixture.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'control'))
from multipath.omr_links import Links,root_file
from multipath.omr_l2 import carrier


def main():
    p=argparse.ArgumentParser()
    for name in ('profile','ready','resume','output'):
        p.add_argument('--'+name,type=Path,required=True)
    p.add_argument('--vpn-address',required=True)
    p.add_argument('--interfaces',nargs='+')
    p.add_argument('--primary-proxy')
    p.add_argument('--preserve-proxy-pids',action='store_true')
    a=p.parse_args()
    if os.geteuid():raise PermissionError('QEMU carrier fault requires root')
    ipaddress.IPv4Address(a.vpn_address)
    a.output.mkdir(parents=True,mode=0o700,exist_ok=True)
    report=dict(status='FAIL',scope=__doc__,restoration=[]);changed=[]
    w=Links(a.profile);settings=w.settings
    pid=int(subprocess.check_output(['systemctl','show',w.unit,'-p','MainPID','--value']))
    def call(command):
        return subprocess.run(w.ssh+[command],capture_output=True,text=True,timeout=8,check=True).stdout
    def vpn_pid():
        d=json.loads(call("ubus call service list '{\"name\":\"multipath-mqvpn\"}'"))
        return d['multipath-mqvpn']['instances']['shared']['pid']
    def proxy_pids():
        data=json.loads(call("ubus call service list '{\"name\":\"multipath-class-proxies\"}'"))
        return {name:r['pid'] for name,r in data.get('multipath-class-proxies',{}).get('instances',{}).items() if r.get('running')}
    def state():
        data=json.loads(root_file('/run/multipath-peer-network/status.json').read_text())
        assert 0<=time.time()-data['acquired_at']<=data['ttl_seconds']
        l2=json.loads(root_file(settings['runtime_status']).read_text())
        assert 0<=time.time()-l2['acquired_at']<=l2['ttl_seconds']
        return dict(paths=data['selected_paths'],links=l2['links'],observed_at=time.time())
    def interrupt(*_):raise InterruptedError('guest carrier fault interrupted')
    old=signal.signal(signal.SIGTERM,interrupt)
    try:
        fixture=int(a.ready.read_text());os.kill(fixture,0)
        assert (Path('/proc')/str(fixture)).stat().st_uid!=0
        initial=state();assert len(initial['paths'])>=2
        available={r['parent_interface'] for r in initial['paths']}
        names=set(a.interfaces) if a.interfaces else available
        if a.primary_proxy:
            assert not a.interfaces and re.fullmatch(r'[A-Za-z0-9_-]{1,48}',a.primary_proxy)
            path='/etc/multipath/class-proxies/'+a.primary_proxy+'.json'
            address=call('jsonfilter -i '+shlex.quote(path)+' -e @.server').strip()
            ipaddress.IPv4Address(address)
            names={r['parent_interface'] for r in initial['paths'] if r['remote_address']==address}
            assert len(names)==1,'the proxy primary is not one current authenticated path'
            report['primary_address']=address
        assert names and names<=available
        resources=[r for r in w.resources.values() if r['interface'] in names]
        assert len(resources)==len(names)
        assert all(r.get('physical_carrier') and r.get('guest_carrier') for r in initial['links'] if r['interface'] in names)
        report.update(before=initial,pid_before=vpn_pid(),fault_started=time.time(),
                      faulted_interfaces=sorted(names),proxy_pids_before=proxy_pids())
        for resource in resources:
            changed.append(resource)
            carrier(resource,False,settings['qemu_monitor'],expected_pid=pid,expected_uid=settings['qemu_uid'])
        deadline=time.monotonic()+20
        while True:
            current=state()
            if len(current['paths'])<=len(available)-len(names) and all(r.get('guest_carrier') is False for r in current['links'] if r['interface'] in names):break
            assert time.monotonic()<deadline,'guest carrier/candidate observations did not converge'
            time.sleep(.2)
        report['during']=current
        assert all(r['physical_carrier'] for r in current['links'] if r['interface'] in names)
        time.sleep(10)
        for resource in changed:
            carrier(resource,True,settings['qemu_monitor'],expected_pid=pid,expected_uid=settings['qemu_uid'])
        changed.clear();report['restored_at']=time.time()
        deadline=time.monotonic()+35
        while True:
            current=state()
            ping=subprocess.run(w.ssh+['ping -c 1 -W 1 '+a.vpn_address],capture_output=True,text=True,timeout=5)
            if len(current['paths'])>=len(available) and ping.returncode==0:break
            assert time.monotonic()<deadline,'authenticated candidates/VPN ICMP did not recover'
            time.sleep(.5)
        report.update(after=current,pid_after=vpn_pid(),recovered_at=time.time(),proxy_pids_after=proxy_pids())
        assert report['pid_before']==report['pid_after'],'MQVPN process restarted'
        if a.preserve_proxy_pids:
            assert report['proxy_pids_before'] and report['proxy_pids_before']==report['proxy_pids_after'],'MPTCP class proxies restarted instead of retaining native flows'
        report['status']='PASS'
    except (Exception,KeyboardInterrupt) as error:report['error']=type(error).__name__+': '+str(error)
    finally:
        for resource in changed:
            try:
                carrier(resource,True,settings['qemu_monitor'],expected_pid=pid,expected_uid=settings['qemu_uid'])
                report['restoration'].append(dict(device=resource['qemu_device'],ok=True))
            except Exception as error:
                report['restoration'].append(dict(device=resource['qemu_device'],error=str(error)))
                report['status']='FAIL'
        signal.signal(signal.SIGTERM,old)
        a.resume.touch()
        (a.output/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(report['status'],report.get('error',''),flush=True)
    return report['status']!='PASS'


if __name__=='__main__':raise SystemExit(main())
