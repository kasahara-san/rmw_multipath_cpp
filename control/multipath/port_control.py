"""Certificate-owner port leases with OS conflict and real listener checks.

A pending reservation opens no firewall. A commit/renew admits only sockets
owned by the enrolled ROS uid and installed router executable. This does not
prove that a ROS message was delivered.
"""
import copy
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
import uuid

from .omr_links import Links, root_file


class ServerPorts:
    def __init__(self, worker, settings):
        if set(settings) != {'ports', 'bind_address', 'ros_uid', 'router_executable'}:
            raise ValueError('invalid port lease enrollment')
        ports = settings['ports']
        if not isinstance(ports, list) or not 32 <= len(ports) <= 64 or len(set(ports)) != len(ports) or any(
                type(p) is not int or not 1024 <= p <= 65535 for p in ports):
            raise ValueError('enroll 32..64 distinct unprivileged application ports')
        address = ipaddress.IPv4Address(settings['bind_address'])
        if address.is_unspecified or address.is_multicast or address.is_link_local or address.is_loopback:
            raise ValueError('port listener needs an exact local overlay address')
        if type(settings['ros_uid']) is not int or settings['ros_uid'] <= 0:
            raise ValueError('ROS listeners must be owned by an ordinary enrolled user')
        root_file(settings['router_executable'])
        forward = worker.profile.get('firewall_forward')
        if not forward or set(forward['ports']) != set(ports) or forward['destination'] != str(address):
            raise ValueError('port pool must match the delegated application firewall')
        self.settings = settings; self.worker = worker; self.lock = threading.RLock()
        self.path = worker.state/'port-leases.json'
        self.leases = json.loads(root_file(self.path, True).read_text()) if self.path.exists() else {}
        self.boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        self.expire()

    def expire(self):
        now = time.time()
        for value in self.leases.values():
            if value['boot_id'] != self.boot or value['expires_at'] <= now or any(
                    row['port'] not in self.settings['ports'] for group in ('active','pending') for row in value.get(group, [])):
                # Keep a bounded allocation hint across reboot. It grants no
                # admission until a fresh certificate request and ELF/socket
                # check succeed again.
                value['expired'] = True

    def save(self):
        Links._write(self.path, self.leases, 0o600)

    def available(self, port):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(socket.AF_INET, kind) as probe:
                if kind == socket.SOCK_STREAM:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    probe.bind((self.settings['bind_address'], port))
                except OSError as error:
                    import errno
                    if error.errno == errno.EADDRINUSE:
                        return False
                    raise
        return True

    def listener(self, port, protocol):
        return self.listener_inventory().get((protocol,port))

    def listener_inventory(self):
        """Read all sockets once per observation, rather than once per class."""
        wanted = {}; address = self.settings['bind_address']
        for protocol in ('tcp','udp'):
            for line in Path('/proc/net/'+protocol).read_text().splitlines()[1:]:
                fields = line.split()
                if len(fields) < 10 or protocol == 'tcp' and fields[3] != '0A':continue
                local, number = fields[1].split(':'); port=int(number,16)
                bound=socket.inet_ntoa(bytes.fromhex(local)[::-1])
                if port in self.settings['ports'] and bound == address and int(fields[7]) == self.settings['ros_uid']:
                    wanted['socket:['+fields[9]+']']=(protocol,port)
        if not wanted:return {}
        # The ROS overlay used by an ordinary user may live below a protected
        # home directory, which this root service intentionally cannot read by
        # pathname.  Treat the root-owned enrolled executable as a content
        # trust anchor and compare it with /proc/<pid>/exe.  UID + exact ELF
        # digest still prevents an unrelated process from opening admission.
        executable = root_file(self.settings['router_executable'])
        executable_digest = hashlib.sha256(executable.read_bytes()).digest()
        found={}
        for process in Path('/proc').iterdir():
            if not process.name.isdigit(): continue
            try:
                if process.stat().st_uid != self.settings['ros_uid']:
                    continue
                bindings=[]
                for fd in (process/'fd').iterdir():
                    binding=wanted.get(os.readlink(fd))
                    if binding:bindings.append(binding)
                if not bindings:
                    continue
                if hashlib.sha256((process/'exe').read_bytes()).digest() != executable_digest:
                    continue
                for binding in bindings:found[binding]=int(process.name)
            except (OSError, PermissionError):
                continue
        return found

    @staticmethod
    def bindings(rows):
        if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
            raise ValueError('port request needs 1..32 classes')
        identifiers = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'id', 'port', 'mode', 'reliability'}:
                raise ValueError('invalid port binding')
            if not isinstance(row['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', row['id']) or row['id'] in identifiers:
                raise ValueError('class identifiers must be distinct')
            identifiers.add(row['id'])
            if type(row['port']) is not int or not 1024 <= row['port'] <= 65535:
                raise ValueError('invalid proposed application port')
            if row['mode'] not in ('mptcp', 'mpquic') or row['reliability'] not in ('reliable', 'best_effort', 'inherit'):
                raise ValueError('invalid class transport/reliability')
            if row['mode'] == 'mptcp' and row['reliability'] != 'reliable':
                raise ValueError('MPTCP cannot reserve a Best Effort lane')
        return copy.deepcopy(rows)

    def verified(self, bindings, inventory=None):
        if inventory is None:inventory=self.listener_inventory()
        observations = []; complete = True
        for row in bindings:
            protocols = ['tcp'] if row['reliability'] == 'reliable' else ['tcp', 'udp']
            for protocol in protocols:
                pid = inventory.get((protocol,row['port']))
                observations.append(dict(id=row['id'], port=row['port'], protocol=protocol,
                    listener_pid=pid, observed_at=time.time(), valid=pid is not None))
                complete = complete and pid is not None
        return complete, observations

    def reserve(self, owner, writer, rows, automatic=True, allowed_ports=None):
        if type(automatic) is not bool: raise ValueError('automatic allocation must be boolean')
        rows = self.bindings(rows); self.expire()
        own = self.leases.get(owner)
        if own and own['writer'] != writer:
            raise PermissionError('port lease belongs to another certificate')
        # Pending and active allocations from other owners stay unavailable.
        occupied = {r['port'] for key, value in self.leases.items() if key != owner and not value.get('expired')
                    for group in ('active', 'pending') for r in value.get(group, [])}
        previous = {r['id']:r for group in ('active', 'pending')
                    for r in (own or {}).get(group, [])}
        pool = self.settings['ports'] if allowed_ports is None else allowed_ports
        if not isinstance(pool, list) or not pool or len(set(pool)) != len(pool) or any(
                type(p) is not int or p not in self.settings['ports'] for p in pool):
            raise ValueError('requested pool exceeds the root delegation')
        result = []
        for row in sorted(rows, key=lambda r:r['id']):
            old = previous.get(row['id'])
            candidates = []
            # A restart may ask for the declarative/default port while this
            # owner's already committed router is listening on a previously
            # negotiated port.  Reuse that verified lease first.  Selecting
            # the now-free default would force both routers to move on every
            # manager restart and can create an endless coordinated-apply
            # loop when the peer apply outlives the HTTP timeout.
            if old and all(old[k] == row[k] for k in ('mode', 'reliability')):
                candidates.append(old['port'])
            candidates.append(row['port'])
            offset = int(hashlib.sha256(row['id'].encode()).hexdigest()[:8],16) % len(pool)
            candidates.extend(pool[offset:]+pool[:offset])
            if not automatic: candidates = [row['port']]
            for port in candidates:
                if port not in pool or port in occupied:
                    continue
                known = any(prior['id'] == row['id'] and prior['port'] == port and all(
                    prior[k] == row[k] for k in ('mode','reliability')) for group in ('active','pending')
                    for prior in (own or {}).get(group, []))
                if known:
                    valid, _ = self.verified([dict(row, port=port)])
                    # A still-pending listener may not have started yet.
                    if not valid and not self.available(port): continue
                elif not self.available(port):
                    continue
                result.append(dict(row, port=port)); occupied.add(port); break
            else:
                raise ValueError('no conflict-free port remains in the enrolled pool')
        if not own and len(self.leases) >= 64:
            self.leases = {key:value for key,value in self.leases.items() if not value.get('expired')}
            if len(self.leases) >= 64: raise ValueError('too many active backend owners')
        self.leases[owner] = dict(own or {}, writer=writer, boot_id=self.boot, expired=False,
            expires_at=time.time()+60, pending=result)
        self.save()
        return dict(ok=True, state='RESERVED_NOT_OPEN', bindings=result, expires_at=self.leases[owner]['expires_at'])

    def dispatch(self, writer, operation, request):
        with self.lock:
            if operation == 'ports-capabilities':
                if set(request) != {'nonce'}: raise ValueError('invalid port capabilities request')
                return dict(ports=self.settings['ports'], bind_address=self.settings['bind_address'],
                    observed_at=time.time(), ttl_seconds=10, automatic_port_negotiation=True)
            allowed = {'nonce', 'owner', 'bindings', 'automatic', 'allowed_ports'} if operation == 'ports-reserve' else {'nonce', 'owner'}
            if set(request) != allowed: raise ValueError('unsupported port lease request')
            owner = request['owner']
            if not isinstance(owner, str) or str(uuid.UUID(owner)) != owner:
                raise ValueError('invalid persistent backend owner')
            if operation == 'ports-reserve':
                return self.reserve(owner, writer, request['bindings'], request['automatic'], request['allowed_ports'])
            self.expire(); value = self.leases.get(owner)
            if operation == 'ports-release':
                if value and value['writer'] != writer:
                    raise PermissionError('port lease belongs to another certificate')
                self.leases.pop(owner, None); self.save()
                return dict(ok=True, state='RELEASED')
            if value is None or value.get('expired'): raise ValueError('port reservation expired; negotiate again')
            if value['writer'] != writer: raise PermissionError('port lease belongs to another certificate')
            if operation == 'ports-status':
                return self.kernel_status(value)
            if operation not in ('ports-commit', 'ports-renew'):
                raise ValueError('unsupported port operation')
            bindings = (value.get('pending') or value.get('active')) if operation == 'ports-commit' else value.get('active')
            if not bindings:
                return dict(ok=True, state='WAITING_FOR_LISTENERS', admitted_ports=[])
            valid, observations = self.verified(bindings)
            if operation == 'ports-commit' and valid and value.get('pending'):
                value['active'] = value.pop('pending')
            value.update(expires_at=time.time()+60, listeners_verified=valid)
            self.save()
            return dict(ok=True, state='ACTIVE' if valid else 'WAITING_FOR_LISTENERS',
                observations=observations, admitted_ports=[r['port'] for r in bindings] if valid else [],
                expires_at=value['expires_at'], delivery='UNMEASURED')

    def kernel_status(self, lease):
        rows=lease.get('active',[])
        valid,observations=self.verified(rows)
        result=dict(ok=True,state='WAITING_FOR_KERNEL',observations=observations,delivery='UNMEASURED')
        if not rows or not valid:return result
        try:
            data=json.loads(root_file(self.worker.profile['runtime_status']).read_text())
            if not 0<=time.time()-data['acquired_at']<=min(data['ttl_seconds'],8):return result
            kernel=data['application_forwarding_kernel'];output=kernel['output']
            for frame in (kernel,output):
                if not 0<=time.time()-frame['observed_at']<=min(frame['ttl_seconds'],8):return result
                if frame['namespace_inode']!=self.worker.l2.leader()[1]:return result
            forward=dict(tcp=set(),udp=set());egress=dict(tcp=set(),udp=set())
            for entry in kernel['value']['nftables']:
                for expression in entry.get('rule',{}).get('expr',[]):
                    match=expression.get('match',{});payload=match.get('left',{}).get('payload',{})
                    if payload.get('protocol') in forward and payload.get('field')=='dport':
                        right=match['right'];forward[payload['protocol']].update(right['set'] if isinstance(right,dict) else [right])
            for entry in output['value']['nftables']:
                value=entry.get('set',{});name=value.get('name','')
                if name not in ('admitted_tcp','admitted_udp'):continue
                for element in value.get('elem',[]):
                    item=element.get('elem',{}) if isinstance(element,dict) else {}
                    if type(item.get('val')) is int and item.get('expires',0)>0:
                        egress[name[len('admitted_'):]].add(item['val'])
            expected=dict(tcp={r['port'] for r in rows},udp={r['port'] for r in rows if r['reliability']!='reliable'})
            if all(expected[p]<=forward[p] and expected[p]<=egress[p] for p in expected):
                result.update(state='KERNEL_APPLIED',kernel_observed_at=kernel['observed_at'],
                    ports={p:sorted(values) for p,values in expected.items()})
        except (OSError,KeyError,ValueError,TypeError):pass
        return result

    def active_protocol_ports(self):
        with self.lock:
            self.expire(); result = dict(tcp=set(),udp=set());inventory=self.listener_inventory()
            for value in self.leases.values():
                if value.get('expired'): continue
                rows = value.get('active', [])
                if rows and self.verified(rows,inventory)[0]:
                    result['tcp'].update(r['port'] for r in rows)
                    result['udp'].update(r['port'] for r in rows if r['reliability']!='reliable')
            return {protocol:sorted(values) for protocol,values in result.items()}

    def active_ports(self):
        result=self.active_protocol_ports()
        return sorted(set(result['tcp'])|set(result['udp']))

    def egress_filter(self):
        """Hybrid/SS TCP proxies create local sockets, bypassing FORWARD.

        Govern only the explicitly delegated application pool/destination.
        A ten-second kernel lease fails closed if this service stops updating.
        Comparison services using other ports are outside this table.
        """
        leader, inode = self.worker.l2.leader()
        execute = lambda *args,**kwargs:self.worker.l2.nft(leader,*args,**kwargs)
        table = 'multipath_application_output'; owner = self.worker.state/'port-output-owner.json'
        expected = dict(namespace_inode=inode, destination=self.settings['bind_address'])
        known = json.loads(root_file(owner,True).read_text()) if owner.exists() else None
        import subprocess
        try:
            execute('-j','list','table','inet',table); exists=True
        except subprocess.CalledProcessError:
            exists=False
        if exists and known != expected:
            raise PermissionError('application output table belongs to another owner')
        Links._write(owner,expected,0o600)
        # One atomic batch prevents a gap between replacing pool and admission.
        script=('delete table inet '+table+'\n' if exists else '')
        script+='add table inet '+table+'\n'
        script+='add set inet '+table+' pool { type inet_service; elements = { '+', '.join(map(str,self.settings['ports']))+' }; }\n'
        permitted=self.active_protocol_ports()
        for protocol,ports in permitted.items():
            script+='add set inet '+table+' admitted_'+protocol+' { type inet_service; flags timeout; timeout 10s; }\n'
            if ports:
                script+='add element inet '+table+' admitted_'+protocol+' { '+', '.join(str(p)+' timeout 10s' for p in ports)+' }\n'
        script+='add chain inet '+table+' output { type filter hook output priority -10; policy accept; }\n'
        prefix='ip daddr '+self.settings['bind_address']+' meta l4proto { tcp, udp } '
        for protocol in permitted:
            script+='add rule inet '+table+' output ip daddr '+self.settings['bind_address']+' '+protocol+' dport @pool '+protocol+' dport @admitted_'+protocol+' counter accept\n'
        script+='add rule inet '+table+' output '+prefix+'th dport @pool counter reject with icmpx type admin-prohibited\n'
        execute('-c','-f','-',input=script);execute('-f','-',input=script)
        return dict(value=json.loads(execute('-j','list','table','inet',table)),
            observed_at=time.time(),ttl_seconds=8,namespace_inode=inode,
            scope='Kernel output admission for Hybrid/SS sockets; separate from FORWARD and ROS delivery')
