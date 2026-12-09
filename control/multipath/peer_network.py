"""Root singleton for pre-VPN authenticated discovery and L2 path admission.

Ordinary ROS nodes never invoke this program. Only the installed root profile
delegates NICs, credentials, the approved container/OMR helper and UDP port.
Discovery results are live HTTPS proofs, never addresses copied from a log.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import shlex
import subprocess
import time
from .omr_links import Links, root_file
from .peer_discovery import Discovery, validate_settings
from .telemetry import Telemetry


class PeerNetwork:
    def __init__(self, profile):
        self.profile = json.loads(root_file(profile, True).read_text())
        allowed = {'role', 'discovery', 'state_directory', 'runtime_status',
                   'l2_profile', 'l2_status', 'udp_port', 'apply_paths', 'vpn_control_port', 'firewall_input', 'firewall_forward', 'mptcp', 'transport_peer_id', 'transport_peers', 'shared_mptcp_protocol', 'shadowsocks_dscp_reflection', 'protocol_control', 'routed_ingress'}
        if set(self.profile)-allowed or self.profile['role'] not in ('client', 'server'):
            raise ValueError('invalid root peer network delegation')
        if type(self.profile.get('shadowsocks_dscp_reflection',False)) is not bool:
            raise ValueError('shadowsocks_dscp_reflection must be boolean')
        validate_settings(self.profile['discovery'])
        for key in ('ca_file', 'certificate_file', 'private_key_file'):
            root_file(self.profile['discovery'][key], True)
        multi = self.profile.get('transport_peers') is not None
        if multi and (self.profile['role'] != 'server' or
                      any(k in self.profile for k in ('udp_port', 'vpn_control_port', 'transport_peer_id'))):
            raise ValueError('transport_peers replaces udp_port, vpn_control_port and transport_peer_id on the server')
        port = self.profile.get('udp_port')
        if not multi and (type(port) is not int or not 1024 <= port <= 65535):
            raise ValueError('invalid enrolled MQVPN port')
        control = self.profile.get('vpn_control_port')
        if control is not None and (type(control) is not int or not 1024 <= control <= 65535
                                    or self.profile['role'] != 'server'):
            raise ValueError('only the server delegates a loopback MQVPN control port')
        firewall = self.profile.get('firewall_input')
        if firewall is not None and (self.profile['role'] != 'server' or
                set(firewall) != {'family', 'table', 'chain'} or firewall['family'] != 'inet' or
                any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,31}', firewall[k]) for k in ('table', 'chain'))):
            raise ValueError('invalid delegated OMR server firewall chain')
        forward = self.profile.get('firewall_forward')
        if forward is not None:
            # With several robots, the tunnel interface and overlay source
            # belong to each robot's own MQVPN server (transport_peers).
            expected = {'family', 'table', 'chain', 'output_interface', 'destination', 'ports'}
            if not multi:
                expected |= {'input_interface', 'source_network'}
            if self.profile['role'] != 'server' or set(forward) != expected or forward['family'] != 'inet':
                raise ValueError('invalid delegated application forwarding')
            for key in sorted(expected & {'table', 'chain', 'input_interface', 'output_interface'}):
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.:-]{0,30}', forward[key]):
                    raise ValueError('invalid application firewall identifier')
            if not multi:
                self._narrow_overlay(forward['source_network'])
            ipaddress.IPv4Address(forward['destination'])
            if not forward['ports'] or len(forward['ports']) > 64 or any(
                    type(p) is not int or not 1024 <= p <= 65535 for p in forward['ports']):
                raise ValueError('only a narrow overlay and explicit application ports may be forwarded')
        self.state = Path(self.profile['state_directory'])
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        root_file(self.state, True)
        self.telemetry = Telemetry(self.state, self.state/'unused-telemetry.sock')
        self.discovery = Discovery(self.profile['discovery'], self.state/'scouting', self.telemetry.event)
        approved = self.discovery.approved
        if multi:
            self.transport_peer = None
            self.transport_peers = self._transport_peers(self.profile['transport_peers'], approved)
            shared = self.profile.get('shared_mptcp_protocol')
            if shared is not None and (not isinstance(shared, dict) or
                    set(shared) != {'scheduler', 'congestion_control'} or any(
                        not isinstance(v, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', v)
                        for v in shared.values())):
                raise ValueError('invalid shared MPTCP scheduler/congestion control')
            control = self.profile.get('protocol_control')
            if control and 'instances' not in control:
                # MPTCP scheduler/CC are namespace-wide sysctls shared by every
                # robot; each robot may change only its own MQVPN server.
                raise ValueError('with several robots, protocol control needs one MQVPN instance per robot')
        else:
            self.transport_peer = self.profile.get('transport_peer_id')
            if self.transport_peer is None and len(approved)==1:
                self.transport_peer = next(iter(approved))
            if self.transport_peer not in approved:
                raise ValueError('bind the VPN to one approved certificate PeerID')
            forward = self.profile.get('firewall_forward') or {}
            self.transport_peers = {self.transport_peer: dict(
                udp_port=self.profile['udp_port'], vpn_control_port=self.profile.get('vpn_control_port'),
                input_interface=forward.get('input_interface'), source_network=forward.get('source_network'))}
        self.route_file = self.state/'routes.json'
        self.routes = json.loads(root_file(self.route_file, True).read_text()) if self.route_file.exists() else {}
        self.last_signature = None
        self.last_error = None
        if self.profile['role'] == 'client':
            self.l2 = Links(self.profile['l2_profile'])
        else:
            from .server_l2 import ServerLinks
            self.l2 = ServerLinks(self.profile['l2_profile'])
        self.routed = None
        if self.profile.get('routed_ingress'):
            if self.profile['role'] != 'server':
                raise ValueError('routed ingress is valid only on the OMR server')
            from .routed_ingress import RoutedIngress
            self.routed = RoutedIngress(self.profile['routed_ingress'], self.l2, self.state)
        self.mptcp = None
        self.reflection = None
        if self.profile.get('mptcp'):
            from .mptcp_paths import MPTCPPaths
            if self.profile['role']=='server' and not self.profile.get('firewall_input'):
                raise ValueError('MPTCP server requires an enrolled input firewall chain')
            self.mptcp = MPTCPPaths(self.profile['mptcp'], self.state,
                self.profile['role'], self.transport_command, self.transport_namespace)
        if self.profile.get('shadowsocks_dscp_reflection'):
            if self.profile['role']!='server' or not self.mptcp:
                raise ValueError('DSCP reflection requires an enrolled server MPTCP port')
            from .flow_qos import ServerFlowQoS
            self.reflection=ServerFlowQoS(self.state,self.transport_namespace,
                lambda *args,**kw:self.l2.nft(self.l2.leader()[0],*args,**kw),
                self.profile['mptcp']['port'])
        self.protocols = None
        if self.profile.get('protocol_control'):
            from .protocol_control import ServerProtocols
            self.protocols = ServerProtocols(self, self.profile['protocol_control'])
            self.discovery.management = self.protocols.dispatch

    @staticmethod
    def _narrow_overlay(value):
        network = ipaddress.IPv4Network(value)
        if network.prefixlen < 24 or network.is_link_local:
            raise ValueError('only a narrow overlay and explicit application ports may be forwarded')
        return network

    @classmethod
    def _transport_peers(cls, value, approved):
        """One MQVPN server per robot: its UDP port, control port, TUN and overlay."""
        if not isinstance(value, dict) or not value:
            raise ValueError('transport_peers must map certificate PeerIDs to their MQVPN servers')
        result = {}
        for identifier, row in value.items():
            if identifier not in approved:
                raise ValueError('every transport peer must be an approved certificate PeerID')
            if not isinstance(row, dict) or set(row) != {
                    'udp_port', 'vpn_control_port', 'input_interface', 'source_network'}:
                raise ValueError('invalid per-robot MQVPN delegation')
            for key in ('udp_port', 'vpn_control_port'):
                if type(row[key]) is not int or not 1024 <= row[key] <= 65535:
                    raise ValueError('invalid per-robot MQVPN port')
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.:-]{0,30}', row['input_interface']):
                raise ValueError('invalid per-robot tunnel interface')
            cls._narrow_overlay(row['source_network'])
            result[identifier] = dict(row)
        for key in ('udp_port', 'vpn_control_port', 'input_interface', 'source_network'):
            if len({r[key] for r in result.values()}) != len(result):
                raise ValueError('every robot needs its own MQVPN '+key)
        return result

    def transport_command(self, *argv):
        if argv[:3]==('ip','mptcp','endpoint') and len(argv)>3 and argv[3] in ('add','delete'):
            self.telemetry.event('owned_mptcp_endpoint_mutation',dict(argv=list(argv)))
        if self.profile['role']=='client':
            return subprocess.run(self.l2.ssh+[shlex.join(argv)], capture_output=True,
                text=True, timeout=8, check=True).stdout
        leader, _ = self.l2.leader()
        return self.l2.ns(leader, *argv)

    def transport_namespace(self):
        if self.profile['role']=='server':
            return self.l2.leader()[1]
        value = self.transport_command('cat', '/proc/sys/kernel/random/boot_id').strip()
        if not re.fullmatch(r'[a-f0-9-]{36}', value):
            raise ValueError('invalid approved OMR boot identity')
        return 'omr:'+value

    def selections(self, status):
        now = time.time()
        l2 = json.loads(root_file(self.profile['l2_status']).read_text())
        if not 0 <= now-l2['acquired_at'] <= min(l2['ttl_seconds'], 10):
            raise RuntimeError('managed L2 inventory is STALE')
        provider = 'omr_server_namespace' if self.profile['role'] == 'client' else 'omr_client'
        # Each robot has its own MQVPN server and scheduler.  One local NIC
        # carries at most one path per robot, but a shared network (mesh,
        # switch, access point) carries paths to several robots at once.
        result = []; pairs = set(); parents = set()
        for path in sorted(status['paths'], key=lambda r: r['acquired_at'], reverse=True):
            if path['state'] != 'AUTHENTICATED_BIDIRECTIONAL' or path['expires_at'] <= now:
                continue
            transport = self.transport_peers.get(path['peer_id'])
            if transport is None:
                continue
            pair = (path['peer_id'], path['local']['physical_id'], path['remote']['physical_id'])
            if pair in pairs or pair[:2] in parents:
                continue
            local = next((r for r in l2['links'] if r['interface'] == path['local']['interface']
                          and r['carrier'] and r['guest_addresses']), None)
            if not local:
                continue
            allowed_providers = {provider}
            if self.profile['role'] == 'client':
                allowed_providers.add('omr_routed_server')
            candidates = [r for r in path.get('remote_managed_endpoints', [])
                          if r['provider'] in allowed_providers and r['expires_at'] > now]
            if not candidates:
                continue
            remote = sorted(candidates, key=lambda r: r['provider'] != 'omr_routed_server')[0]
            if remote['provider'] == 'omr_routed_server':
                local_address = next((a for a in local['guest_addresses']
                    if not ipaddress.ip_address(a).is_link_local), None)
                gateway = next(iter(local.get('guest_gateways', [])), None)
                if not local_address or not gateway or not local.get('routed_dhcp'):
                    continue
            else:
                local_address = next((a for a in local['guest_addresses']
                    if ipaddress.ip_address(a).is_link_local), None)
                gateway = None
                if not local_address:
                    continue
            row = dict(peer_id=path['peer_id'], local_interface=local['guest_interface'],
                local_address=local_address, remote_address=remote['address'],
                local_physical_id=pair[1], remote_physical_id=pair[2],
                parent_interface=local['interface'], port=transport['udp_port'],
                acquired_at=path['acquired_at'], expires_at=min(path['expires_at'], remote['expires_at']),
                authentication='MTLS_BIDIRECTIONAL', native_vpn_path='UNMEASURED',
                provider=remote['provider'])
            if gateway:
                row['gateway'] = gateway
            if self.profile['role'] == 'client':
                row['resource_id'] = local['qemu_netdev']
            else:
                row['namespace_leader'] = local['namespace_leader']
            result.append(row); pairs.add(pair); parents.add(pair[:2])
        for identifier in {r['peer_id'] for r in result}:
            if sum(1 for r in result if r['peer_id'] == identifier) > 8:
                raise ValueError('MQVPN native path capacity is eight per robot; explicit selection is required')
        # Wildcard server sockets need an unambiguous per-peer /32 reply route.
        if len({r['remote_address'] for r in result}) != len(result):
            raise ValueError('repeated remote IPv4LL needs per-local-address server socket routing; not supported yet')
        # Proof acquisition times change independently on each NIC. They must
        # not reorder one peer's path file or create false topology events.
        return sorted(result,key=lambda r:(r['peer_id'],r['local_physical_id'],r['remote_physical_id'],
                                          r['local_address'],r['remote_address']))

    def management_paths(self, status, selected):
        """Publish only fresh host paths proven for an admitted transport pair."""
        now = time.time()
        pairs = {(r['peer_id'], r['local_physical_id'], r['remote_physical_id']) for r in selected}
        result = []
        for path in status.get('paths', []):
            if path.get('state') != 'AUTHENTICATED_BIDIRECTIONAL' or path.get('expires_at', 0) <= now:
                continue
            if path.get('peer_id') not in self.transport_peers:
                continue
            local, remote = path.get('local', {}), path.get('remote', {})
            if (path['peer_id'], local.get('physical_id'), remote.get('physical_id')) not in pairs:
                continue
            try:
                source = ipaddress.IPv4Address(local['address'])
                destination = ipaddress.IPv4Address(remote['address'])
            except (KeyError, ValueError):
                continue
            if any(a.is_loopback or a.is_multicast or a.is_unspecified for a in (source, destination)):
                continue
            interface = local.get('interface')
            if not isinstance(interface, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,31}', interface):
                continue
            result.append(dict(address=str(destination), local_address=str(source),
                local_interface=interface, peer_id=path['peer_id'],
                local_physical_id=local['physical_id'], remote_physical_id=remote['physical_id'],
                expires_at=path['expires_at']))
        # Prefer an ordinary direct/DHCP address, then a matched IPv4LL pair.
        # A mixed-scope proof remains a last resort. Duplicate probes never
        # create duplicate SSH attempts.
        def rank(row):
            source = ipaddress.ip_address(row['local_address']).is_link_local
            destination = ipaddress.ip_address(row['address']).is_link_local
            return (0 if not source and not destination else 1 if source and destination else 2,
                    row['local_physical_id'], row['local_address'], row['address'])
        unique = {}
        for row in sorted(result, key=rank):
            unique.setdefault((row['local_interface'], row['local_address'], row['address']), row)
        rows = list(unique.values())
        # Keep the per-robot SSH candidate budget when several robots share NICs.
        return [row for identifier in sorted({r['peer_id'] for r in rows})
                for row in [r for r in rows if r['peer_id'] == identifier][:16]]

    def server_routes(self, selected):
        if getattr(self,'profile',{}).get('role')=='client':
            inode = self.transport_namespace()
            execute = self.transport_command
        else:
            leader, inode = self.l2.leader()
            execute = lambda *argv: self.l2.ns(leader, *argv)
        wanted = {r['remote_address']: dict(interface=r['local_interface'],
            source=r['local_address'], namespace_inode=inode,
            **({'gateway':r['gateway']} if r.get('gateway') else {})) for r in selected}
        current = json.loads(execute('ip', '-j', '-N', '-4', 'route', 'show', 'table', 'main'))
        for address, value in wanted.items():
            ipaddress.IPv4Address(address)
            old = next((r for r in current if r['dst'] in (address, address+'/32')), None)
            known = self.routes.get(address)
            signatures = (known or {}).get('allowed_signatures', [known] if known else [])
            if old and (old.get('protocol') not in (187, '187') or not known or
                        known['namespace_inode'] != inode or not any(
                            old.get('dev') == s['interface'] and old.get('prefsrc') == s['source'] and
                            old.get('gateway') == s.get('gateway')
                            for s in signatures)):
                raise PermissionError('peer route is already owned by another network manager')
        # Journal ownership before the first route mutation so a daemon crash
        # can recover its own partly applied transaction without adopting a
        # similarly numbered route from another owner.
        original = self.routes
        journal = dict(original)
        for address, value in wanted.items():
            previous = journal.get(address)
            signatures = previous.get('allowed_signatures', [previous]) if previous else []
            signatures = [dict(interface=s['interface'], source=s['source'],
                               **({'gateway':s['gateway']} if s.get('gateway') else {})) for s in signatures]
            candidate = dict(interface=value['interface'], source=value['source'],
                             **({'gateway':value['gateway']} if value.get('gateway') else {}))
            if candidate not in signatures:
                signatures.append(candidate)
            journal[address] = dict(value, allowed_signatures=signatures)
        Links._write(self.route_file, journal, 0o600)
        self.routes = journal
        for address, value in wanted.items():
            route = ['ip', 'route', 'replace', address+'/32']
            if value.get('gateway'):
                route += ['via', value['gateway']]
            route += ['dev', value['interface'], 'src', value['source'], 'proto', '187']
            if not value.get('gateway'):
                route += ['scope', 'link']
            execute(*route)
        for address, value in original.items():
            if address in wanted or value['namespace_inode'] != inode:
                continue
            matches = [r for r in current if r['dst'] in (address, address+'/32') and
                       r.get('protocol') in (187, '187') and r.get('dev') == value['interface']]
            if matches:
                execute('ip', 'route', 'del', address+'/32', 'dev', value['interface'], 'proto', '187')
        self.routes = wanted
        Links._write(self.route_file, self.routes, 0o600)

    def tick(self):
        routed_status = None
        if self.routed:
            try:
                routed_status = self.routed.reconcile()
                self.discovery.settings['routed_endpoints'] = [dict(
                    interface=routed_status['interface'], address=routed_status['external_address'])]
            except Exception as error:
                routed_status = dict(status='UNKNOWN',observed_at=time.time(),
                    expires_at=time.time()+5,error=str(error))
                self.discovery.settings['routed_endpoints'] = []
        status = self.discovery.status()
        selected = self.selections(status)
        status['peer_management_paths'] = self.management_paths(status, selected)
        signature = [(r['local_interface'], r['local_address'], r['remote_address'], r['port']) for r in selected]
        if self.profile.get('apply_paths', False):
            if self.profile['role'] == 'server':
                self.server_routes(selected)
                if self.profile.get('firewall_input'):
                    self.server_firewall(selected)
                if self.profile.get('firewall_forward'):
                    status['application_forwarding_kernel'] = self.server_forwarding(
                        {r['peer_id'] for r in selected})
            else:
                payload = dict(paths=[dict(interface=r['local_interface'], address=r['remote_address'],
                                          port=r['port'], resource_id=r['resource_id'],
                                          provider=r.get('provider','omr_server_namespace')) for r in selected])
                reply = subprocess.run(self.l2.ssh+['/usr/libexec/rmw-multipath/peer-paths'],
                    input=json.dumps(payload), text=True, capture_output=True, timeout=10, check=True)
                status['omr_admission'] = json.loads(reply.stdout)
            if self.mptcp:
                try:
                    if self.profile['role']=='client':
                        self.server_routes(selected)
                    else:
                        self.l2.delegate_mptcp()
                        self.shared_mptcp_settings()
                        self.server_firewall(selected, protocol='tcp', port=self.profile['mptcp']['port'])
                    status['mptcp'] = self.mptcp.reconcile(self.local_endpoints(selected))
                    if self.reflection:
                        status['shadowsocks_dscp_reflection']=self.reflection.reconcile()
                except Exception as error:
                    status['mptcp'] = dict(state='ERROR', error=str(error), subflows='UNMEASURED')
        if signature != self.last_signature:
            self.telemetry.event('authenticated_transport_candidates_changed', dict(paths=selected,
                applied=self.profile.get('apply_paths', False)))
            self.last_signature = signature
        status.update(acquired_at=time.time(), ttl_seconds=8, selected_paths=selected,
                      role=self.profile['role'], path_configuration_applied=self.profile.get('apply_paths', False),
                      scope='Authenticated pre-VPN candidates; native VPN counters and ROS delivery are separate observations')
        observed = {identifier: self.vpn_observation(row['vpn_control_port'])
                    for identifier, row in self.transport_peers.items() if row.get('vpn_control_port')}
        if observed:
            status['shared_mqvpn_by_peer'] = observed
            if self.transport_peer in observed:
                status['shared_mqvpn'] = observed[self.transport_peer]
        if routed_status is not None:
            status['routed_ingress'] = routed_status
        if self.protocols:
            if self.protocols.ports:
                status['application_ports'] = dict(admitted_ports=self.protocols.ports.active_ports(),
                    observed_at=time.time(), ttl_seconds=8, delivery='UNMEASURED')
            journal = self.protocols.journal
            status['protocol_generation'] = 'initial'
            if journal.exists():
                transaction = json.loads(root_file(journal, True).read_text())
                if transaction.get('status') != 'APPLYING':
                    status['protocol_generation'] = str(journal.stat().st_mtime_ns)
                else:
                    status['protocol_generation'] = None
        with self.telemetry.lock:
            self.telemetry.expire(); self.telemetry.db.commit()
            status['recent_events'] = [dict(observed_at=t, event=e, detail=json.loads(d))
                for t, e, d in self.telemetry.db.execute(
                    'SELECT observed,event,detail FROM history ORDER BY id DESC LIMIT 30')]
        return status

    def shared_mptcp_settings(self):
        """With several robots, the control PC's node file owns the MPTCP sysctls."""
        wanted = self.profile.get('shared_mptcp_protocol')
        if not wanted:
            return
        for key, path, sysctl in [
                ('scheduler', '/proc/sys/net/mptcp/scheduler', 'net.mptcp.scheduler'),
                ('congestion_control', '/proc/sys/net/ipv4/tcp_congestion_control',
                 'net.ipv4.tcp_congestion_control')]:
            if self.transport_command('cat', path).strip() != wanted[key]:
                self.transport_command('sysctl', '-q', '-w', sysctl+'='+wanted[key])

    @staticmethod
    def local_endpoints(selected):
        """One MPTCP endpoint per local NIC, however many robots it reaches."""
        unique = {}
        for row in selected:
            unique.setdefault(row['local_physical_id'], row)
        return list(unique.values())

    def server_firewall(self, selected, protocol='udp', port=None):
        leader, inode = self.l2.leader()
        f = self.profile['firewall_input']; family = f['family']; table = f['table']; chain = f['chain']
        name = 'multipath_peer_admission' if protocol=='udp' else 'multipath_mptcp_admission'
        target = 'multipath_peer_input' if protocol=='udp' else 'multipath_mptcp_input'
        owner = self.state/('firewall-owner.json' if protocol=='udp' else 'mptcp-firewall-owner.json')
        comment = 'multipath-peer-admission' if protocol=='udp' else 'multipath-mptcp-admission'
        prior = json.loads(root_file(owner, True).read_text()) if owner.exists() else None
        same = prior == dict(namespace_inode=inode, **f)
        def exists(kind, value):
            try:
                self.l2.nft(leader, '-j', 'list', kind, family, table, value)
                return True
            except subprocess.CalledProcessError:
                return False
        has_set = exists('set', name); has_chain = exists('chain', target)
        if not same and (has_set or has_chain):
            raise PermissionError('server admission nftables names belong to another owner')
        parent = json.loads(self.l2.nft(leader, '-j', 'list', 'chain', family, table, chain))
        Links._write(owner, dict(namespace_inode=inode, **f), 0o600)
        script = ''
        if not has_set:
            script += f'add set {family} {table} {name} {{ type ifname . ipv4_addr . inet_service; flags timeout; timeout 10s; }}\n'
        if not has_chain:
            script += f'add chain {family} {table} {target}\n'
        script += f'flush set {family} {table} {name}\nflush chain {family} {table} {target}\n'
        if selected:
            entries = ', '.join(sorted({'"'+r['local_interface']+'" . '+r['remote_address']+' . '+str(r['port'] if port is None else port)+' timeout 10s' for r in selected}))
            script += f'add element {family} {table} {name} {{ {entries} }}\n'
        script += f'add rule {family} {table} {target} iifname . ip saddr . {protocol} dport @{name} accept\n'
        if not any(row.get('rule', {}).get('comment') == comment
                   for row in parent['nftables']):
            script += f'insert rule {family} {table} {chain} jump {target} comment "{comment}"\n'
        self.l2.nft(leader, '-f', '-', input=script)

    def server_forwarding(self, permitted):
        """Admit application ports from each robot's tunnel that has a live path."""
        leader, inode = self.l2.leader(); f = self.profile['firewall_forward']
        family, table, parent = (f[k] for k in ('family', 'table', 'chain'))
        target = 'multipath_application_forward'; owner = self.state/'forward-owner.json'
        prior = json.loads(root_file(owner, True).read_text()) if owner.exists() else None
        try:
            self.l2.nft(leader, '-j', 'list', 'chain', family, table, target)
            exists = True
        except subprocess.CalledProcessError:
            exists = False
        if exists and prior != dict(namespace_inode=inode, family=family, table=table, chain=parent):
            raise PermissionError('application forwarding chain belongs to another owner')
        inventory = json.loads(self.l2.nft(leader, '-j', 'list', 'chain', family, table, parent))
        Links._write(owner, dict(namespace_inode=inode, family=family, table=table, chain=parent), 0o600)
        script = '' if exists else f'add chain {family} {table} {target}\n'
        script += f'flush chain {family} {table} {target}\n'
        groups = self.protocols.ports.active_protocol_ports() if self.protocols and self.protocols.ports else {'th':f['ports']}
        if permitted is True or permitted is False:
            permitted = set(self.transport_peers) if permitted else set()
        for identifier in sorted(permitted):
            transport = self.transport_peers.get(identifier)
            if not transport:
                continue
            for protocol,managed_ports in groups.items():
                if not managed_ports:continue
                ports = ', '.join(str(p) for p in managed_ports)
                selector = 'meta l4proto { tcp, udp } th' if protocol=='th' else protocol
                script += (f'add rule {family} {table} {target} iifname "{transport["input_interface"]}" '
                    f'oifname "{f["output_interface"]}" ip saddr {transport["source_network"]} '
                    f'ip daddr {f["destination"]} ct state {{ new, established, related }} '
                    f'{selector} dport {{ {ports} }} counter accept\n')
        if not any(r.get('rule', {}).get('comment') == 'multipath-application-forward'
                   for r in inventory['nftables']):
            script += f'insert rule {family} {table} {parent} jump {target} comment "multipath-application-forward"\n'
        self.l2.nft(leader, '-f', '-', input=script)
        output = self.protocols.ports.egress_filter() if self.protocols and self.protocols.ports else None
        return dict(value=json.loads(self.l2.nft(leader, '-j', 'list', 'chain', family, table, target)), output=output,
                    observed_at=time.time(), ttl_seconds=8, namespace_inode=inode)

    def vpn_observation(self, control_port=None):
        now = time.time()
        if control_port is None:
            control_port = self.profile['vpn_control_port']
        try:
            leader, _ = self.l2.leader()
            # This is a fixed read-only request, executed in the approved
            # namespace. The control socket never listens on a WAN address.
            program = '''import socket,json,sys
out={}
for cmd in ('get_status','get_stats'):
 s=socket.create_connection(('127.0.0.1',int(sys.argv[1])),1)
 s.settimeout(1);s.sendall(json.dumps(dict(cmd=cmd)).encode()+b'\\n');s.shutdown(socket.SHUT_WR)
 data=b''
 while len(data)<=262144:
  b=s.recv(65536)
  if not b:break
  data+=b
 s.close()
 if len(data)>262144:raise ValueError('native VPN status exceeds the size limit')
 out[cmd]=json.loads(data)
print(json.dumps(out))
'''
            reply = self.l2.ns(leader, '/usr/bin/python3', '-c', program, str(control_port))
            return dict(status='FRESH', observed_at=now, expires_at=now+5,
                        value=json.loads(reply), provenance='Read-only native MQVPN loopback control API in the OMR server namespace')
        except Exception as error:
            return dict(status='UNKNOWN', observed_at=now, expires_at=now+5,
                        value=None, error=str(error))

    def close(self):
        self.discovery.close()
        if self.routed:self.routed.close()
        self.telemetry.close()


def main(profile):
    if os.geteuid():
        raise PermissionError('physical peer management runs in its enrolled root service')
    worker = PeerNetwork(profile); stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    worker.discovery.start()
    try:
        while not stopped:
            try:
                status = worker.tick()
            except Exception as error:
                status = dict(state='UNKNOWN', acquired_at=time.time(), ttl_seconds=8,
                              error=str(error), selected_paths=[])
                if str(error) != worker.last_error:
                    worker.telemetry.event('peer_network_error', dict(error=str(error)))
                worker.last_error = str(error)
            Links._write(Path(worker.profile['runtime_status']), status, 0o644)
            for _ in range(10):
                if stopped:
                    break
                time.sleep(.1)
    finally:
        worker.close()
