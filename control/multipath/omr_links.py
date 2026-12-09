"""Privileged physical-L2 reconciliation around the existing OMR QEMU guest.

This service acquires no peer trust and never claims VPN/ROS delivery. It
attaches approved Ethernet NICs, mirrors carrier to virtio, and publishes
fresh guest IPv4LL addresses for the separately authenticated path manager.
"""
import fnmatch
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from .omr_l2 import attach,carrier


def root_file(path,private=False):
    path=Path(path).resolve();st=path.stat()
    if st.st_uid!=0 or st.st_mode & (0o077 if private else 0o022):
        raise PermissionError('root-owned protected file required: '+str(path))
    return path


class Links:
    def __init__(self,profile):
        self.profile=json.loads(root_file(profile).read_text())
        self.settings=self.profile
        allowed={'include','exclude','qemu_unit','qemu_uid','qemu_executable',
                 'qemu_monitor','address_status','ssh','state_directory','runtime_status',
                 'routed_dhcp'}
        if set(self.settings)-allowed:
            raise ValueError('unknown OMR L2 delegation setting')
        routed=self.settings.get('routed_dhcp', [])
        if not isinstance(routed,list) or len(routed)>8:
            raise ValueError('invalid routed DHCP delegation')
        self.routed={}
        for row in routed:
            if (not isinstance(row,dict) or set(row)!={'interface','network_section'} or
                    not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}',row['interface']) or
                    not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,31}',row['network_section'])):
                raise ValueError('invalid routed DHCP interface enrollment')
            if row['interface'] in self.routed:
                raise ValueError('duplicate routed DHCP interface enrollment')
            self.routed[row['interface']]=row['network_section']
        self.state=Path(self.settings['state_directory'])
        self.state.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.saved=self.state/'resources.json'
        self.resources=json.loads(self.saved.read_text()) if self.saved.exists() else {}
        self.carriers={};self.pid=None;self.vpn_paths=None
        self.key=root_file(self.settings['ssh']['identity_file'],True)
        self.known=root_file(self.settings['ssh']['known_hosts_file'])
        if not self.settings.get('include'):raise ValueError('approved interfaces are required')
        self.unit=self.settings['qemu_unit']
        if not re.fullmatch(r'[a-zA-Z0-9_.@-]+\.service',self.unit):raise ValueError('invalid QEMU unit')
        ssh=self.settings['ssh']
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+',ssh['host']):raise ValueError('invalid OMR host')
        if ssh.get('user','root')!='root':raise ValueError('OMR L2 helper requires its root enrollment')
        self.ssh=['ssh','-i',str(self.key),'-o','BatchMode=yes','-o','IdentitiesOnly=yes',
            '-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+str(self.known),
            '-o','ConnectTimeout=3','root@'+ssh['host']]

    def forget_stale(self,pid):
        """Keep only hot-plug records that belong to QEMU process PID and to a managed NIC.

        Hot-plugged NICs live only as long as their QEMU process: a new
        appliance (rebuilt, PC rebooted, crash) has none of them, so the
        records of a previous process are dropped and the NICs re-attached.
        A NIC removed from `include` (or now excluded) is no longer managed."""
        if self.pid!=pid:
            self.carriers.clear();self.pid=pid;self.vpn_paths=None
            owner=self.state/'qemu.json'
            previous=json.loads(owner.read_text()).get('pid') if owner.exists() else None
            if previous!=pid:self.resources={}
            self._write(owner,dict(pid=pid),0o600)
        self.resources={k:v for k,v in self.resources.items()
            if any(fnmatch.fnmatchcase(v['interface'],p) for p in self.settings['include'])
            and not any(fnmatch.fnmatchcase(v['interface'],p) for p in self.settings.get('exclude',[]))}

    def tick(self):
        now=time.time()
        path=root_file(self.settings['address_status'])
        observed=json.loads(path.read_text())
        if not 0<=now-observed.get('acquired_at',0)<=min(observed.get('ttl_seconds',0),10):
            raise RuntimeError('physical address inventory is STALE')
        pid=int(subprocess.check_output(['systemctl','show',self.unit,'-p','MainPID','--value'],text=True))
        if pid<=1:raise RuntimeError('waiting for the approved OMR QEMU service')
        executable=Path('/proc')/str(pid)/'exe'
        if executable.resolve()!=Path(self.settings['qemu_executable']).resolve():
            raise PermissionError('QEMU service executable identity mismatch')
        st=executable.resolve().stat()
        if st.st_uid!=0 or st.st_mode&0o022:raise PermissionError('QEMU executable is writable by another user')
        self.forget_stale(pid)
        monitor=self.settings['qemu_monitor'];uid=self.settings['qemu_uid']
        eligible={}
        for row in observed['interfaces']:
            interface=row['interface'];base=Path('/sys/class/net')/interface
            if not any(fnmatch.fnmatchcase(interface,p) for p in self.settings['include']):continue
            if any(fnmatch.fnmatchcase(interface,p) for p in self.settings.get('exclude',[])):continue
            if not (base/'device').exists():continue
            if (base/'wireless').exists():continue  # routed Wi-Fi requires a separate provider
            if row['carrier']:
                resource=attach(interface,monitor,expected_pid=pid,expected_uid=uid)
                if resource['changed']:self.carriers.pop(resource['qemu_netdev'],None)
                self.resources[resource['qemu_netdev']]=resource
            mac=(base/'address').read_text().strip()
            eligible[mac]=bool(row['carrier'])
        desired=[]
        for identifier,resource in self.resources.items():
            interface=resource['interface'];base=Path('/sys/class/net')/interface
            mac=(base/'address').read_text().strip() if (base/'address').exists() else None
            up=eligible.get(mac,False)
            if self.carriers.get(identifier)!=up:
                carrier(resource,up,monitor,expected_pid=pid,expected_uid=uid)
                self.carriers[identifier]=up
            desired.append(dict(id=identifier,guest_mac=resource['guest_mac'],
                network_section=self.routed.get(resource['interface'], '')))
        self._write(self.saved,self.resources,0o600)
        payload=json.dumps({'links':desired})
        result=subprocess.run(self.ssh+['/usr/libexec/rmw-multipath/l2-sync'],input=payload,
                              capture_output=True,text=True,timeout=8,check=True)
        guest=json.loads(result.stdout)
        links=[]
        for identifier,resource in self.resources.items():
            peer=next((r for r in guest['links'] if r['mac']==resource['guest_mac']),{})
            addresses=[]
            for entry in peer.get('addresses','').split():
                address=ipaddress.ip_interface(entry)
                if address.version==4 and not address.ip.is_loopback:addresses.append(str(address.ip))
            gateways=[]
            for entry in peer.get('gateways','').split():
                address=ipaddress.ip_address(entry)
                if address.version==4 and not address.is_unspecified:gateways.append(str(address))
            physical_carrier=bool(self.carriers.get(identifier))
            guest_carrier=peer.get('carrier')
            links.append(dict(resource,carrier=physical_carrier and guest_carrier is True,
                physical_carrier=physical_carrier,guest_carrier=guest_carrier,
                guest_ifindex=peer.get('ifindex'),guest_interface=peer.get('interface'),
                guest_addresses=addresses,guest_gateways=gateways,
                routed_dhcp=bool(self.routed.get(resource['interface']))))
        ready=any(r['carrier'] and r['guest_addresses'] for r in links)
        try:self.sync_vpn_paths(links)
        except (OSError,subprocess.SubprocessError) as error:
            # Never let the VPN path list stop L2 reconciliation; retried next tick.
            print('MQVPN path update failed: '+str(error),flush=True)
        return dict(state='L2_READY' if ready else 'L2_ADDRESS_PENDING',acquired_at=now,ttl_seconds=8,qemu_pid=pid,
                    links=links,scope='L2 addressing/carrier only; peer/VPN/ROS delivery is separate')

    def sync_vpn_paths(self,links):
        """Let a newly attached NIC join the shared MQVPN client.

        The client opens paths only on the interfaces it starts with (it
        re-adds those after an outage by itself).  When a guest NIC that it
        does not know gets carrier, add it to the list and restart the client
        once; names of removed NICs stay listed, so unplugging never restarts."""
        names={r['guest_interface'] for r in links
               if r['carrier'] and isinstance(r.get('guest_interface'),str)
               and re.fullmatch(r'eth[1-9][0-9]?',r['guest_interface'])}
        if not names:return
        if self.vpn_paths is None:
            p=subprocess.run(self.ssh+['uci -q get multipath_mqvpn.multipath.path'],
                             capture_output=True,text=True,timeout=8)
            if p.returncode:return  # runtime not installed yet; its installer writes the list
            self.vpn_paths=set(p.stdout.split())
        if names<=self.vpn_paths:return
        wanted=sorted(self.vpn_paths|names,key=lambda n:int(n[3:]))[:8]  # MQVPN_MAX_PATHS
        script=['uci -q delete multipath_mqvpn.multipath.path || true']
        script+=['uci add_list multipath_mqvpn.multipath.path='+n for n in wanted]
        script+=['uci commit multipath_mqvpn','/etc/init.d/multipath-mqvpn restart']
        subprocess.run(self.ssh+['sh -s'],input='\n'.join(script)+'\n',text=True,
                       capture_output=True,timeout=30,check=True)
        print('MQVPN paths now '+' '.join(wanted),flush=True)
        self.vpn_paths=set(wanted)

    @staticmethod
    def _write(path,value,mode):
        path.parent.mkdir(parents=True,exist_ok=True)
        pending=path.with_suffix('.pending');pending.write_text(json.dumps(value,indent=2)+'\n')
        pending.chmod(mode);pending.replace(path)


def main(profile):
    if os.geteuid():raise PermissionError('L2 network management requires its root service')
    worker=Links(profile);stopped=False
    def stop(*_):
        nonlocal stopped
        stopped=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    while not stopped:
        try:status=worker.tick()
        except Exception as error:
            status=dict(state='UNKNOWN',acquired_at=time.time(),ttl_seconds=8,error=str(error),links=[])
        worker._write(Path(worker.settings['runtime_status']),status,0o644)
        for _ in range(20):
            if stopped:break
            time.sleep(.1)
