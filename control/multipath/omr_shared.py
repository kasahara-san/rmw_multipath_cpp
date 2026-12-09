"""Root-delegated class flows through OMR's shared MQVPN and MPTCP proxies.

The existing peer singleton owns authenticated physical paths and the existing
OMR procd service owns MQVPN. This driver owns only the application routing
selection. It never starts a VPN per ROS class or alters application processes.
"""
import copy
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import time
import uuid

from .omr_links import Links, root_file


class OMRShared:
    def __init__(self, profile, state):
        self.profile = profile
        self.config = profile['omr_shared']
        required = {'l2_profile', 'peer_status', 'destination',
                                'local_address', 'ports', 'uplink_interface',
                                'gateway', 'route_table', 'rule_priority'}
        if not required <= set(self.config) or set(self.config)-required-{
                'mptcp', 'protocol_control', 'port_management', 'role', 'transport_peer_id'}:
            raise ValueError('invalid shared OMR delegation')
        # On a control PC serving several robots, the peer-network status
        # lists every robot; each backend reads only its own robot's rows.
        self.transport_peer = self.config.get('transport_peer_id')
        if self.transport_peer is not None and (not isinstance(self.transport_peer, str) or
                not re.fullmatch(r'[0-9a-f-]{36}', self.transport_peer)):
            raise ValueError('transport_peer_id must be a certificate PeerID')
        if type(self.config.get('mptcp', False)) is not bool:
            raise ValueError('MPTCP enrollment must be boolean')
        if type(self.config.get('port_management', False)) is not bool:
            raise ValueError('port management enrollment must be boolean')
        for key in ('destination', 'local_address'):
            address = ipaddress.IPv4Address(self.config[key])
            if address.is_link_local or address.is_loopback or address.is_multicast or address.is_unspecified:
                raise ValueError('application addresses must be non-link-local unicast overlay addresses')
        ports = self.config['ports']
        if not isinstance(ports, list) or not 1 <= len(ports) <= 64 or len(set(ports)) != len(ports) or any(
                type(p) is not int or not 1024 <= p <= 65535 for p in ports):
            raise ValueError('shared OMR requires explicit delegated application ports')
        self.role = self.config.get('role', 'router')
        if self.role not in ('server', 'router'):
            raise ValueError('shared OMR role must be server or router')
        # Only the robot-side OMR Router owns an OpenWrt appliance.  The
        # control-side OMR Server owns listeners in its enrolled server
        # namespace and must never call Router-only SSH helpers.
        self.l2 = Links(self.config['l2_profile']) if self.role == 'router' else None
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', self.config['uplink_interface']):
            raise ValueError('invalid enrolled OMR uplink')
        ipaddress.IPv4Address(self.config['gateway'])
        for key in ('route_table', 'rule_priority'):
            if type(self.config[key]) is not int or not 1000 <= self.config[key] <= 30000:
                raise ValueError('invalid delegated host application routing range')
        self.state = Path(state)/'omr-shared'
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.request = None
        self.last_error = None
        self.applied = None
        self.applied_signature = None
        self.next_tick = 0
        self.protocols = None
        if self.config.get('protocol_control') and self.role == 'router':
            from .protocol_control import ClientProtocols
            self.protocols = ClientProtocols(self.config['protocol_control'], self.l2, self.state)
        if self.config.get('port_management') and self.role != 'router':
            raise ValueError('automatic port negotiation is coordinated by the OMR Router')
        if self.config.get('port_management') and not self.protocols:
            raise ValueError('port negotiation requires authenticated protocol control')
        owner = self.state/'port-owner.json'
        if not owner.exists():
            Links._write(owner, dict(owner=str(uuid.uuid4())), 0o600)
        self.port_owner = json.loads(root_file(owner, True).read_text())['owner']
        self.port_lease = None

    def negotiate_ports(self, request):
        if not self.config.get('port_management'):
            raise ValueError('automatic port negotiation is not enrolled')
        remote = self.protocols.remote('ports-capabilities')
        if set(remote['ports']) != set(self.config['ports']):
            raise ValueError('root-delegated application port pools differ between endpoints')
        rows = [dict(id=name, port=c['port'], mode=c.get('mode', request['mode']), reliability=c['reliability'])
                for name,c in request['classes'].items()]
        pool = request.get('network', {}).get('port_pool')
        allowed = self.config['ports'] if pool is None else [p for p in self.config['ports']
            if pool.get('start',28000) <= p <= pool.get('end',28999)]
        if len(allowed) < len(rows):
            raise ValueError('policy port pool does not fit the root-delegated application pool')
        result = self.protocols.remote('ports-reserve', dict(owner=self.port_owner, bindings=rows,
            automatic=request.get('network', {}).get('automatic_classification', False), allowed_ports=allowed))
        if any(row['port'] not in self.config['ports'] for row in result['bindings']):
            raise PermissionError('peer allocated an undelegated application port')
        self.port_lease = result
        return dict(ok=True, ports={row['id']:row['port'] for row in result['bindings']},
                    state=result['state'], expires_at=result['expires_at'])

    def commit_ports(self):
        if not self.config.get('port_management'):
            raise ValueError('port negotiation is not root-enrolled')
        result = self.protocols.remote('ports-commit', dict(owner=self.port_owner))
        self.port_lease = result
        if result['state']=='ACTIVE':
            deadline=time.monotonic()+8
            while True:
                result=self.protocols.remote('ports-status',dict(owner=self.port_owner))
                self.port_lease=result
                if result['state']=='KERNEL_APPLIED':return dict(result,state='ACTIVE')
                if time.monotonic()>=deadline:
                    raise RuntimeError('remote application admission did not reach the kernel')
                time.sleep(.2)
        return result

    @staticmethod
    def _command(*argv):
        return subprocess.run(list(argv), capture_output=True, text=True,
                              timeout=8, check=True).stdout

    def host_routing(self, release=False):
        """Reserve one narrow destination rule; never replace the main table."""
        if getattr(self, 'role', 'router') == 'server':
            # Router-initiated TCP/UDP lanes terminate at the server-side
            # proxy.  Replies use the accepted socket, so the control host
            # needs no route to the robot overlay and must not bypass OMR.
            return
        c = self.config
        table, priority = str(c['route_table']), str(c['rule_priority'])
        target = c['destination']+'/32'
        owner = self.state/'host-route-owner.json'
        expected = {k: c[k] for k in ('destination', 'uplink_interface', 'gateway',
                                     'route_table', 'rule_priority')}
        known = json.loads(root_file(owner, True).read_text()) if owner.exists() else None
        if known is not None and known != expected:
            raise PermissionError('host application route delegation changed; release the previous owner first')
        rules = json.loads(self._command('ip', '-j', '-4', 'rule'))
        collision = [r for r in rules if r.get('priority') == c['rule_priority']]
        if any(not (r.get('dst', '').split('/')[0] == c['destination'] and
                    str(r.get('table')) == table and r.get('src', 'all') == 'all' and
                    not any(k in r for k in ('fwmark', 'iif', 'oif', 'ipproto', 'dport', 'sport', 'uidrange', 'not')))
               for r in collision) or collision and known is None:
            raise PermissionError('host application rule belongs to another manager')
        result = subprocess.run(['ip', '-N', '-j', '-4', 'route', 'show', 'table', table],
                                text=True, capture_output=True, timeout=8)
        if result.returncode not in (0, 2):
            raise RuntimeError('cannot inspect host application routing table')
        # iproute2 5.x can leave an unterminated '[' on stdout when the
        # table does not exist. Exit code 2 is the empty-table case here.
        routes = [] if result.returncode == 2 else json.loads(result.stdout or '[]')
        if routes and known is None or any(not (r.get('protocol') in (187, '187') and
                r.get('dst') == 'default' and
                (r.get('type') in ('unreachable', '7', 7) and r.get('metric') == 32760 or
                 r.get('dev') == c['uplink_interface'] and r.get('gateway') == c['gateway'])) for r in routes):
            raise PermissionError('host application routing table contains foreign routes')
        if release:
            if collision:
                self._command('ip', '-4', 'rule', 'del', 'priority', priority, 'to', target, 'table', table)
            if routes:
                self._command('ip', '-4', 'route', 'flush', 'table', table, 'proto', '187')
            return
        Links._write(owner, expected, 0o600)
        self._command('ip', '-4', 'route', 'replace', 'unreachable', 'default',
                      'table', table, 'metric', '32760', 'proto', '187')
        self._command('ip', '-4', 'route', 'replace', 'default', 'table', table,
                      'via', c['gateway'], 'dev', c['uplink_interface'], 'proto', '187')
        if not collision:
            self._command('ip', '-4', 'rule', 'add', 'priority', priority, 'to', target, 'table', table)

    def plan(self, request, check_protocols=True):
        rows = []
        role = getattr(self, 'role', 'router')
        protocols = request.get('network', {}).get('protocols', {})
        # Scheduler/CC must be applied by the common protocol reconciler;
        # accepting a selector without changing the live VPN is misleading.
        if any(k in request.get('network', {}) for k in ('scheduler', 'congestion_control')):
            raise ValueError('use network.protocols for common protocol settings')
        if protocols and role == 'router':
            if not getattr(self, 'protocols', None):
                raise ValueError('shared OMR protocol control is not root-enrolled')
            if check_protocols:
                self.protocols.validate(protocols)
        elif protocols:
            # The Router is the only endpoint that changes common MPTCP and
            # MQVPN settings.  Its authenticated protocol-control transaction
            # applies the matching server settings before it commits the
            # client change.  The Server backend therefore validates intent
            # at the policy/root boundary but must not invoke Router-only SSH
            # control or pretend to apply the same transaction a second time.
            if set(protocols) - {'mptcp', 'mpquic'}:
                raise ValueError('unknown shared OMR protocol')
        for name, c in request['classes'].items():
            mode = c.get('mode', request['mode'])
            supported = ['mpquic', 'mptcp'] if self.config.get('mptcp') else ['mpquic']
            if mode not in supported:
                raise ValueError('shared OMR mode is not enrolled (MPQUIC only unless MPTCP is delegated)')
            if mode == 'mptcp' and c['reliability'] != 'reliable':
                raise ValueError('MPTCP cannot provide true Best Effort; select MPQUIC for this class')
            if c['port'] not in self.config['ports']:
                raise ValueError('application port is not root-delegated')
            if c.get('allowed_paths') or c.get('redundancy') or c.get('reinjection', 'off') != 'off' or any(
                    k in c for k in ('scheduler', 'transport_congestion_control')):
                raise ValueError('shared MQVPN uses common physical paths and protocol settings')
            rows.append(dict(id=name, mode=mode,
                role='client' if role == 'router' else 'server',
                port=c['port'], priority=c['priority'], dscp=c['dscp'],
                reliability=c['reliability'], resource=dict(shared=True),
                local_address=self.config['local_address'],
                peer_address=self.config['destination']))
        return rows

    def _flows(self, rows):
        if getattr(self, 'role', 'router') == 'server':
            return dict(ok=True, flows=len([r for r in rows if r['mode'] == 'mptcp']),
                        state='SERVER_LISTENER_ENROLLED', changed=False,
                        delivery='UNMEASURED')
        if not self.config.get('mptcp'):
            return dict(ok=True, flows=0, state='NOT_ENROLLED')
        flows = [dict(id=r['id'], port=r['port'], dscp=r['dscp'])
                 for r in sorted(rows, key=lambda r: r['port']) if r['mode']=='mptcp']
        reply = subprocess.run(self.l2.ssh+['/usr/libexec/rmw-multipath/mptcp-flows'],
            input=json.dumps(dict(flows=flows)), text=True,
            capture_output=True, timeout=15, check=True)
        value = json.loads(reply.stdout)
        if not value.get('ok'):
            raise RuntimeError('OMR did not apply encrypted MPTCP class flows')
        return value

    def _apply_rows(self, rows):
        flows = self._flows(rows)
        routing = self._routing([r['port'] for r in rows if r['mode']=='mpquic'])
        return dict(routing, mptcp=flows, uses_mpquic=any(r['mode']=='mpquic' for r in rows))

    @staticmethod
    def _rows_signature(rows):
        """Return only the root-owned settings that change the data plane."""
        return tuple((r['id'], r['mode'], r['port'], r['dscp'], r['reliability'])
                     for r in sorted(rows, key=lambda row: row['id']))

    def _routing(self, ports):
        if getattr(self, 'role', 'router') == 'server':
            return dict(ok=True, state='SERVER_FORWARDING_ENROLLED',
                        ports=len(set(ports)), tunnel_address_present=False,
                        delivery='UNMEASURED')
        reply = subprocess.run(self.l2.ssh+['/usr/libexec/rmw-multipath/application-routing'],
            input=json.dumps(dict(ports=sorted(set(ports)))), text=True,
            capture_output=True, timeout=12, check=True)
        value = json.loads(reply.stdout)
        if not value.get('ok'):
            raise RuntimeError('OMR did not apply application routing')
        return value

    def apply(self, request):
        rows = self.plan(request)
        protocol_result = None
        if request.get('network', {}).get('protocols') and getattr(self, 'role', 'router') == 'router':
            protocol_result = self.protocols.apply(request['network']['protocols'])
        elif request.get('network', {}).get('protocols'):
            protocol_result = dict(changed=False, state='COORDINATED_BY_OMR_ROUTER')
        self.host_routing()
        self.applied = self._apply_rows(rows)
        self.applied_signature = self._rows_signature(rows)
        self.request = copy.deepcopy(request)
        self.last_error = None
        return dict(state=self.status()['state'], shared_tunnel=True,
                    backend_restarted=bool(protocol_result and protocol_result['changed']), applications_restarted=False,
                    protocol_changes=protocol_result, data_plane_ready='UNVERIFIED')

    def snapshot_runtime(self, request):
        return (self.protocols.snapshot() if getattr(self, 'role', 'router') == 'router' and
                request.get('network', {}).get('protocols') else None)

    def restore_runtime(self, snapshot):
        if snapshot is not None and getattr(self, 'role', 'router') == 'router':
            self.protocols.restore(snapshot)

    def tick(self):
        if self.request is None or time.monotonic() < self.next_tick:
            return
        self.next_tick = time.monotonic()+2
        try:
            rows = self.plan(self.request, check_protocols=False)
            signature = self._rows_signature(rows)
            # Do not rewrite the MPTCP proxy flows on every lease tick.  The
            # small application-routing helper is deliberately idempotent and
            # must still run: an OpenWrt firewall reload removes its narrow
            # forward exception, and the helper detects/restores that exact
            # owned rule without restarting MQVPN or replacing its TUN.
            needs_apply = (self.applied is None or
                           getattr(self, 'applied_signature', None) != signature or
                           (any(r['mode'] == 'mpquic' for r in rows) and
                            not self.applied.get('tunnel_address_present')))
            self.host_routing()
            if needs_apply:
                self.applied = self._apply_rows(rows)
                self.applied_signature = signature
            else:
                routing = self._routing([r['port'] for r in rows
                                         if r['mode'] == 'mpquic'])
                self.applied = dict(routing,
                    mptcp=self.applied.get('mptcp', {}),
                    uses_mpquic=any(r['mode'] == 'mpquic' for r in rows))
            if self.config.get('port_management'):
                try:
                    self.port_lease = self.protocols.remote('ports-renew', dict(owner=self.port_owner))
                except (RuntimeError, OSError):
                    ports = self.negotiate_ports(self.request)['ports']
                    if ports != {name:c['port'] for name,c in self.request['classes'].items()}:
                        raise RuntimeError('PORT_REALLOCATION_REQUIRED: remote port conflict after lease loss')
                    self.commit_ports()
                if self.port_lease.get('state') == 'WAITING_FOR_LISTENERS':
                    self.commit_ports()
            self.last_error = None
        except Exception as error:
            self.last_error = str(error)

    def status(self):
        now = time.time()
        candidates = []
        management = []
        peer_error = None
        native_mpquic = {"status": "UNKNOWN", "connected": False, "active_paths": 0}
        try:
            data = json.loads(root_file(self.config['peer_status']).read_text())
            if not 0 <= now-data['acquired_at'] <= min(data['ttl_seconds'], 10):
                raise RuntimeError('authenticated physical path inventory is STALE')
            peer = getattr(self, 'transport_peer', None)
            candidates = [r for r in data['selected_paths'] if r['expires_at'] > now
                          and (peer is None or r.get('peer_id') == peer)]
            management = [r for r in data.get('peer_management_paths', []) if r['expires_at'] > now
                          and (peer is None or r.get('peer_id') == peer)]
            if getattr(self, 'role', 'router') == 'server':
                observation = (data.get('shared_mqvpn', {}) if peer is None else
                               data.get('shared_mqvpn_by_peer', {}).get(peer, {}))
                if (observation.get('status') == 'FRESH' and
                        observation.get('expires_at', 0) > now):
                    native = observation.get('value', {}).get('get_status', {})
                    clients = native.get('clients', []) if native.get('ok') else []
                    active = sum(1 for client in clients for path in client.get('paths', [])
                                 if path.get('state_label') == 'active')
                    native_mpquic = {"status": "FRESH", "connected": bool(clients),
                                     "clients": len(clients), "active_paths": active}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            peer_error = str(error)
        mpquic_ready = ((self.applied or {}).get('tunnel_address_present') if
                        getattr(self, 'role', 'router') == 'router' else
                        native_mpquic['connected'])
        state = ('RELEASED' if self.request is None else 'ERROR' if self.last_error else
                 'WAITING_FOR_PATHS' if not candidates else
                 'WAITING_FOR_VPN' if (self.applied or {}).get('uses_mpquic') and not mpquic_ready else
                 'APPLICATION_ROUTES_APPLIED')
        flows = []
        protocol_generation = 'initial'
        journal = self.state/'protocol-transaction.json'
        if journal.exists():
            transaction = json.loads(root_file(journal, True).read_text())
            protocol_generation = None if transaction.get('status') == 'APPLYING' else str(journal.stat().st_mtime_ns)
        generation = (self.applied or {}).get('tunnel_generation')
        if self.request and generation:
            for name, c in self.request['classes'].items():
                if c.get('mode', self.request['mode']) == 'mpquic':
                    flows.append(dict(id=name, mode='mpquic', tunnel_generation=generation,
                        observation='Shared native process/TUN generation; individual path changes do not reset links'))
        return dict(state=state, error=self.last_error, observed_at=now,
            expires_at=now+5, authenticated_candidates=candidates,
            peer_management_paths=management,
            peer_observation_error=peer_error, routing=self.applied,
            native_mpquic=native_mpquic,
            shared_tunnel=True, applications_restarted=False,
            flows=flows,
            transport_generation=protocol_generation,
            port_lease=getattr(self, 'port_lease', None),
            ros_delivery='UNMEASURED', native_vpn_validation='UNMEASURED',
            scope='Application routing and authenticated candidates; native VPN and ROS delivery require separate measurements')

    def capabilities(self):
        result = dict(shared_mqvpn=True, installed_modes=['mpquic', 'mptcp'] if self.config.get('mptcp') else ['mpquic'],
            application_ports=self.config['ports'], scheduler_selection=False,
            congestion_control_selection=False, per_class_transports=bool(self.config.get('mptcp')),
            limitation='Only root-enrolled modes and ports; native delivery, ROS and QoS require separate measurements')
        if getattr(self, 'protocols', None):
            try:
                result.update(self.protocols.capabilities())
                result.update(scheduler_selection=True, congestion_control_selection=True)
            except Exception as error:
                result.update(protocol_common_settings=True, protocol_observation_error=str(error),
                    mptcp=dict(status='UNKNOWN', schedulers=[], congestion_controls=[]),
                    mpquic=dict(status='UNKNOWN', schedulers=[], congestion_controls=[]))
        result['automatic_port_negotiation'] = self.config.get('port_management', False)
        return result

    def release(self):
        self.applied = self._apply_rows([])
        self.applied_signature = self._rows_signature([])
        self.host_routing(release=True)
        self.request = None
        self.last_error = None
        port_release = None
        if self.config.get('port_management'):
            try:
                port_release = self.protocols.remote('ports-release', dict(owner=self.port_owner))
                self.port_lease = None
            except Exception as error:
                port_release = dict(state='RELEASE_UNCONFIRMED', error=str(error), expires_with_lease=True)
        return dict(ok=True, state='RELEASED', shared_vpn_stopped=False,
                    applications_restarted=False, remote_ports=port_release)
