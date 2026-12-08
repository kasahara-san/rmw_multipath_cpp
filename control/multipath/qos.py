"""Shared Linux egress QoS implementation, usable by either privileged host helper."""
from __future__ import annotations

import argparse
import base64
import socket
import struct
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import subprocess


def plan_for(cfg, role):
    backend = cfg.mode_config['backend']
    selected = [p for p in cfg.paths if p['enabled']]
    if backend == 'direct':
        interfaces = [p[role + '_interface'] for p in selected]
        cake = interfaces
    else:
        interfaces = (['mqvpn0'] if backend == 'mqvpn' else ['br-omr-lan']) if role == 'control' else ['br-omr-srv']
        cake = interfaces
    return dict(schema_version=1, role=role, interfaces=interfaces, cake_interfaces=cake,
                priority_control=cfg.data['system']['priority_control'],
                bandwidth_mbps=sum(p['bandwidth_mbps'] for p in selected),
                classes=[dict(id=c['id'], dscp=c['dscp'], port=c['port'],
                              bandwidth_limit_mbps=c.get('bandwidth_limit_mbps'))
                         for c in cfg.data['traffic_classes']])


def validate_plan(plan):
    if plan.get('schema_version') != 1 or plan.get('role') not in {'control', 'machine'}:
        raise ValueError('invalid QoS schema or role')
    if type(plan.get('priority_control')) is not bool:
        raise ValueError('priority_control must be boolean')
    for key in ('interfaces', 'cake_interfaces'):
        if not isinstance(plan.get(key), list) or len(plan[key]) > 8:
            raise ValueError('invalid QoS interfaces')
        if any(not isinstance(i, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,14}', i) or i == 'lo' for i in plan[key]):
            raise ValueError('invalid QoS interface name')
    if not set(plan['cake_interfaces']) <= set(plan['interfaces']):
        raise ValueError('CAKE interface is not selected')
    bandwidth = plan.get('bandwidth_mbps')
    if type(bandwidth) not in (int, float) or not math.isfinite(bandwidth) or not 0 < bandwidth <= 1e6:
        raise ValueError('invalid aggregate bandwidth')
    if plan.get('diffserv', 'diffserv4') not in {'diffserv4', 'diffserv8'}:
        raise ValueError('unsupported CAKE priority map')
    if not isinstance(plan.get('classes'), list) or not 1 <= len(plan['classes']) <= 32:
        raise ValueError('invalid QoS class count')
    for c in plan['classes']:
        if type(c.get('dscp')) is not int or not 0 <= c['dscp'] <= 63:
            raise ValueError('invalid DSCP')
        limit = c.get('bandwidth_limit_mbps')
        if limit is not None and (type(limit) not in (int, float) or not math.isfinite(limit) or not 0 < limit <= 1e6):
            raise ValueError('invalid class bandwidth')
        if c.get('port') is not None and (type(c['port']) is not int or not 1024<=c['port']<=65535):
            raise ValueError('invalid class port')
        if limit is not None and sum(other['dscp'] == c['dscp'] for other in plan['classes']) > 1:
            if c.get('port') is None or any(other is not c and other['dscp']==c['dscp'] and
                                          other.get('port')==c['port'] for other in plan['classes']):
                raise ValueError('classes sharing a DSCP require distinct ports for policing')
    return plan


def tc_commands(plan):
    """Return only argv arrays; policy values are never evaluated by a shell."""
    validate_plan(plan)
    commands = []
    for interface in plan['cake_interfaces']:
        commands.append(['tc', 'qdisc', 'replace', 'dev', interface, 'root', 'cake', 'bandwidth',
                         f"{plan['bandwidth_mbps']:g}mbit",
                         plan.get('diffserv','diffserv4') if plan['priority_control'] else 'besteffort', 'dual-srchost'])
    for interface in plan['interfaces']:
        for index, c in enumerate(plan['classes']):
            limit = c.get('bandwidth_limit_mbps')
            if limit is None:
                continue
            for family, offset in [('ip', 0), ('ipv6', 128)]:
                selectors = ([['ip_proto',proto,direction,str(c['port'])]
                              for proto in ('tcp','udp') for direction in ('src_port','dst_port')]
                             if c.get('port') is not None else [[]])
                for variant,selector in enumerate(selectors):
                    commands.append(['tc', 'filter', 'replace', 'dev', interface, 'egress', 'protocol', family,
                                     'pref', str(12000 + offset + index*4 + variant), 'flower', 'ip_tos',
                                     f"0x{c['dscp'] << 2:02x}/0xfc", *selector, 'action', 'police',
                                     'index',str(63000+index), 'rate', f'{limit:g}mbit',
                                     'burst', str(max(16384,min(1048576,int(limit*1e6/8*.02)))), 'drop'])
    return commands


def _qdisc_netlink(interface, saved=None):
    """Capture/replay the kernel's own root options without tc's time rounding.

    Only root KIND/OPTIONS/STAB attributes are replayed, never statistics or a
    foreign class hierarchy. Interface delegation is validated by apply_plan.
    """
    index=socket.if_nametoindex(interface)
    if saved is not None:
        original=base64.b64decode(saved,validate=True)
        if len(original)<20 or struct.unpack_from('=i',original,4)[0]!=index:raise ValueError('qdisc snapshot belongs to a different interface generation')
        current=_qdisc_netlink(interface)
        if current is not None and struct.unpack_from('=I',base64.b64decode(current),8)[0]!=0:
            # fq_codel FLOWS is creation-only, even when its value and
            # qdisc handle are unchanged. Recreate rather than change it.
            subprocess.run(['tc','qdisc','delete','dev',interface,'root'],capture_output=True,timeout=10,check=True)
    with socket.socket(socket.AF_NETLINK,socket.SOCK_RAW,socket.NETLINK_ROUTE) as sock:
        sock.settimeout(2);sock.bind((0,0))
        if saved is None:
            body=struct.pack('=BBHiIII',0,0,0,index,0,0,0)
            kind,flags=38,0x301  # RTM_GETQDISC, REQUEST | DUMP
        else:
            body=base64.b64decode(saved,validate=True)
            if len(body)<20 or struct.unpack_from('=i',body,4)[0]!=index:
                raise ValueError('qdisc snapshot belongs to a different interface generation')
            # fq_codel exports floor(ticks * 1024 / 1000) microseconds, but
            # imports floor(usec * 1000 / 1024) ticks. Replaying that rounded
            # value directly loses a tick on every rollback. Invert the export
            # and round the input upward so the actual CoDel ticks are restored.
            attrs=[];position=20;name=None
            while position+4<=len(body):
                size,attribute=struct.unpack_from('=HH',body,position)
                value=body[position+4:position+size]
                if attribute&0x3fff==1:name=value.rstrip(b'\0')
                attrs.append((attribute,value));position+=(size+3)&~3
            if name==b'fq_codel':
                adjusted=[]
                for attribute,value in attrs:
                    if attribute&0x3fff==2:
                        options=bytearray(value);position=0
                        while position+4<=len(options):
                            size,key=struct.unpack_from('=HH',options,position)
                            if key&0x3fff in (1,3,7) and size==8:
                                usec=struct.unpack_from('=I',options,position+4)[0]
                                if usec!=0xffffffff:
                                    ticks=(usec*1000+1023)//1024
                                    struct.pack_into('=I',options,position+4,(ticks*1024+999)//1000)
                            position+=(size+3)&~3
                        value=bytes(options)
                    item=struct.pack('=HH',len(value)+4,attribute)+value
                    adjusted.append(item+b'\0'*((-len(item))%4))
                body=body[:20]+b''.join(adjusted)
            kind,flags=36,0x505  # RTM_NEWQDISC, REQUEST | ACK | REPLACE | CREATE
        sock.send(struct.pack('=IHHII',16+len(body),kind,flags,1,0)+body)
        captured=None
        while True:
            packet=sock.recv(262144);offset=0
            while offset+16<=len(packet):
                length,msg,_,sequence,_=struct.unpack_from('=IHHII',packet,offset)
                if length<16:raise ValueError('invalid kernel netlink message')
                payload=packet[offset+16:offset+length];offset+=(length+3)&~3
                if sequence!=1:continue
                if msg==2:
                    error=struct.unpack_from('=i',payload)[0]
                    if error:raise OSError(-error,os.strerror(-error))
                    if saved is not None:return
                if msg==3:return captured
                if saved is None and msg==36 and len(payload)>=20:
                    _,_,_,dev,_,parent,_=struct.unpack_from('=BBHiIII',payload)
                    if dev!=index or parent!=0xffffffff:continue
                    attrs=b'';position=20
                    while position+4<=len(payload):
                        size,attribute=struct.unpack_from('=HH',payload,position)
                        if size<4 or position+size>len(payload):raise ValueError('invalid qdisc attributes')
                        aligned=(size+3)&~3
                        if attribute&0x3fff in (1,2,8):attrs+=payload[position:position+aligned]
                        position+=aligned
                    captured=base64.b64encode(payload[:20]+attrs).decode()

def apply_plan(plan, state_path, management_interfaces=None):
    validate_plan(plan)
    if os.geteuid() != 0:
        raise PermissionError('QoS changes require the network-management helper')
    def run(args, check=True):
        return subprocess.run(args, capture_output=True, text=True, timeout=10, check=check)
    # A request cannot redirect QoS onto an OS management/default-route NIC.
    if management_interfaces is None:
        defaults = json.loads(run(['ip', '-j', 'route', 'show', 'default']).stdout)
        management = {r['dev'] for r in defaults if 'dev' in r}
    else:
        # Only a root-owned delegation profile may provide this override. WAN
        # NICs can carry default routes; that does not make them management NICs.
        management = set(management_interfaces)
    if management & set(plan['interfaces']):
        raise ValueError('refusing QoS changes on a management/default-route interface')
    for interface in plan['interfaces']:
        if not Path('/sys/class/net', interface).exists():
            raise ValueError('QoS interface is absent: ' + interface)
    previous = json.loads(state_path.read_text()) if state_path.exists() else {}
    if not previous:
        actions=json.loads(run(['tc','-j','actions','ls','action','police'],False).stdout or '[]')
        actions=[entry for row in actions for entry in row.get('actions',[row])]
        if any(63000<=a.get('index',a.get('options',{}).get('index',0))<63032 for a in actions):
            raise ValueError('reserved police action is already owned; restore its state file first')
    touched=set(previous.get('interfaces',[]) + plan['interfaces'])
    snapshots={}
    for interface in touched:
        if not Path('/sys/class/net',interface).exists():continue
        qdiscs=json.loads(run(['tc','-j','qdisc','show','dev',interface]).stdout)
        roots=[q for q in qdiscs if q.get('root')]
        root=roots[0] if roots else dict(kind='noqueue')
        # Do not erase a foreign classful hierarchy that cannot be reproduced.
        if root['kind'] not in {'cake','fq_codel','noqueue','pfifo_fast'}:
            raise ValueError('cannot safely preserve existing qdisc '+root['kind']+' on '+interface)
        baseline_filters=json.loads(run(['tc','-j','filter','show','dev',interface,'egress'],False).stdout or '[]')
        if not previous and any(12000<=f.get('pref',0)<12256 for f in baseline_filters):
            raise ValueError('reserved QoS filter priority is already owned; restore its state file first')
        snapshots[interface]=dict(root=root,raw_qdisc=_qdisc_netlink(interface),clsact=any(q['kind']=='clsact' for q in qdiscs))
    def execute(target,old):
        for interface in old.get('cake_interfaces',[]):
            if interface not in target['cake_interfaces'] and Path('/sys/class/net',interface).exists():
                run(['tc','qdisc','delete','dev',interface,'root'],False)
        for interface in set(old.get('interfaces',[]) + target['interfaces']):
            if not Path('/sys/class/net',interface).exists():continue
            installed=json.loads(run(['tc','-j','filter','show','dev',interface,'egress'],False).stdout or '[]')
            for preference in {f['pref'] for f in installed if 12000<=f.get('pref',0)<12256}:
                run(['tc','filter','delete','dev',interface,'egress','pref',str(preference)],False)
        for interface in target['interfaces']:
            if 'qdisc clsact ' not in run(['tc','qdisc','show','dev',interface]).stdout:
                run(['tc','qdisc','add','dev',interface,'clsact'])
        for args in tc_commands(target):run(args)
    def restore_root(interface,snapshot):
        if snapshot['root']['kind'] == 'noqueue':
            run(['tc','qdisc','delete','dev',interface,'root'],False)
        else:
            if snapshot['raw_qdisc'] is None:raise RuntimeError('root qdisc snapshot is missing')
            _qdisc_netlink(interface,snapshot['raw_qdisc'])
    state_path.parent.mkdir(parents=True,exist_ok=True)
    baseline_path=state_path.with_suffix('.baseline.json')
    baseline=json.loads(baseline_path.read_text()) if baseline_path.exists() else dict(interfaces={},provenance='Initial kernel state captured before this helper first changed each interface')
    for interface,snapshot in snapshots.items():baseline['interfaces'].setdefault(interface,snapshot)
    baseline_path.write_text(json.dumps(baseline)+'\n');baseline_path.chmod(0o600)
    transaction=state_path.with_suffix('.transaction.json')
    transaction.write_text(json.dumps(dict(status='APPLYING',before=previous,candidate=plan,interfaces=snapshots))+'\n')
    try:execute(plan,previous)
    except Exception as failure:
        try:
            if previous:execute(previous,plan)
            else:
                for interface in plan['interfaces']:
                    for preference in [*range(12000,12008),*range(12100,12108)]:
                        run(['tc','filter','delete','dev',interface,'egress','pref',str(preference)],False)
            for interface,snapshot in snapshots.items():
                restore_root(interface,snapshot)
                if not snapshot['clsact']:
                    run(['tc','qdisc','delete','dev',interface,'clsact'])
            transaction.write_text(json.dumps(dict(status='RESTORED',error=str(failure)))+'\n')
        except Exception as recovery:
            transaction.write_text(json.dumps(dict(status='FAILED',error=str(failure),recovery_error=str(recovery)))+'\n')
            raise RuntimeError('QoS apply failed and actual queue restoration failed: '+str(recovery)) from failure
        raise RuntimeError('QoS apply failed; previous queues and filters restored') from failure
    temporary = state_path.with_suffix('.tmp')
    temporary.write_text(json.dumps(plan) + '\n')
    temporary.replace(state_path)
    transaction.write_text(json.dumps(dict(status='COMMITTED'))+'\n')


def restore_baseline(state_path):
    """Restore the original kernel queues, not just the last YAML plan."""
    if os.geteuid()!=0:raise PermissionError('QoS restoration requires the network helper')
    state_path=Path(state_path);baseline_path=state_path.with_suffix('.baseline.json')
    if not baseline_path.exists():return dict(status='UNKNOWN',reason='No original QoS snapshot was captured')
    baseline=json.loads(baseline_path.read_text());missing=[i for i in baseline['interfaces'] if not Path('/sys/class/net',i).exists()]
    if missing:raise RuntimeError('Original QoS cannot yet be restored for absent interfaces: '+','.join(missing))
    def run(args,check=True):return subprocess.run(args,capture_output=True,text=True,timeout=10,check=check)
    for interface,snapshot in baseline['interfaces'].items():
        for preference in [*range(12000,12008),*range(12100,12108)]:
            run(['tc','filter','delete','dev',interface,'egress','pref',str(preference)],False)
        if snapshot['root']['kind'] == 'noqueue':run(['tc','qdisc','delete','dev',interface,'root'],False)
        elif snapshot.get('raw_qdisc') is not None:
            # A matching kind can still have a different auto-assigned handle;
            # RTM_NEWQDISC cannot replace that handle in place.
            run(['tc','qdisc','delete','dev',interface,'root'],False)
            _qdisc_netlink(interface,snapshot['raw_qdisc'])
        else:raise RuntimeError('Original qdisc options are unavailable for '+interface)
        # A new foreign filter added during the experiment keeps its clsact.
        foreign_filters=any(json.loads(run(['tc','-j','filter','show','dev',interface,direction],False).stdout or '[]') for direction in ('egress','ingress'))
        if not snapshot['clsact'] and not foreign_filters:
            run(['tc','qdisc','delete','dev',interface,'clsact'],False)
    state_path.unlink(missing_ok=True)
    return dict(status='RESTORED',interfaces=list(baseline['interfaces']))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    apply_plan(json.loads(args.plan.read_text()), args.state)


if __name__ == '__main__':
    main()

