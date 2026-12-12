"""Zenoh HELLO candidates plus certificate-bound PeerID and per-NIC proofs.

Scouting is the official Zenoh implementation. Authentication is standard
mutual TLS/HTTPS. A ZID, claimed identity, ping, or old log never admits a path.
No VPN or ROS application is started by this optional discovery component.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import math
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import threading
import time
from urllib.parse import urlsplit
import uuid
from cryptography import x509
from cryptography.x509.oid import ExtensionOID

URI = 'urn:rmw-multipath:peer:'
# Root copies of the Zenoh programs (install-peer-network.py puts them here
# with their private libzenohc.so one level up, matching their RPATH).  The
# service cannot read the user's checkout (ProtectHome) and a ROS prefix
# registration is not part of the normal installation.
PROGRAM_DIRECTORY = Path('/usr/local/lib/multipath-peer-network/bin')


def _program(settings, name):
    """Command that runs NAME: the root copy, else `ros2 run` (older installs)."""
    directory = Path(settings.get('program_directory', PROGRAM_DIRECTORY))
    if (directory/name).is_file():
        return [str(directory/name)]
    return ['ros2', 'run', 'rmw_multipath_cpp', name]


def _program_environment(settings, environment):
    """ENVIRONMENT with the root copy's ament prefix (its share/ directory) first."""
    prefix = str(Path(settings.get('program_directory', PROGRAM_DIRECTORY)).parent)
    rest = [item for item in environment.get('AMENT_PREFIX_PATH', '').split(':') if item]
    return dict(environment, AMENT_PREFIX_PATH=':'.join([prefix, *rest]))
# Four physical interfaces plus their authenticated and bootstrap candidates
# can make one cycle take longer than twelve seconds on modest CPUs.  Keep a
# successful proof across two such cycles.  Carrier loss is still removed by
# the live L2 inventory, so this lease does not delay local unplug handling.
AUTHENTICATED_PATH_LEASE_SECONDS = 30
# Path proofs are network control traffic (CS6).  At the default DSCP 0 they
# queue behind application classes on a saturated path, time out (1 s) and
# let the lease of a path that carries traffic expire, which withdraws the
# path from the transports and admission.  Accepted connections inherit the
# listening socket's TOS.
CONTROL_TOS = 48 << 2


def peer_zid(identifier):
    return format(int(hashlib.sha256(identifier.encode()).hexdigest()[:32], 16) or 1, 'x')


def peer_id(certificate):
    values = [value for kind, value in certificate.get('subjectAltName', [])
              if kind == 'URI' and value.startswith(URI)]
    if len(values) != 1:
        raise ValueError('exactly one certificate PeerID URI is required')
    return str(uuid.UUID(values[0][len(URI):]))


def local_id(path):
    certificate = x509.load_pem_x509_certificate(Path(path).read_bytes())
    names = certificate.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
    return peer_id(dict(subjectAltName=[('URI', value) for value in
        names.get_values_for_type(x509.UniformResourceIdentifier)]))


def validate_settings(settings):
    allowed={'enabled','ca_file','certificate_file','private_key_file','approved_peer_ids',
        'server_name','scout_port','https_port','bootstrap','multicast','probe_timeout_seconds',
        'routed_endpoints'}
    if not isinstance(settings,dict) or set(settings)-allowed:
        raise ValueError('unsupported authenticated discovery setting')
    if type(settings.get('enabled',True)) is not bool or type(settings.get('multicast',True)) is not bool:
        raise ValueError('discovery enabled/multicast must be boolean')
    if not settings.get('enabled',True):return
    for key in ('ca_file','certificate_file','private_key_file'):
        value=settings.get(key)
        if not isinstance(value,str) or not (value.startswith('/') or value.startswith('~/')) or any(c in value for c in '\r\n'):
            raise ValueError('discovery TLS credentials require an absolute or home-relative path')
    peers=settings.get('approved_peer_ids')
    if not isinstance(peers,list) or not 1<=len(peers)<=64:
        raise ValueError('discovery requires explicit approved certificate PeerIDs')
    for identifier in peers:
        if str(uuid.UUID(identifier))!=identifier:raise ValueError('invalid persistent PeerID')
    for key,default in (('scout_port',29990),('https_port',29991)):
        if type(settings.get(key,default)) is not int or not 1024<=settings.get(key,default)<=65535:
            raise ValueError('invalid discovery port')
    if settings.get('scout_port',29990)==settings.get('https_port',29991):raise ValueError('Scout and HTTPS ports must differ')
    timeout=settings.get('probe_timeout_seconds',1)
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not .1<=timeout<=3:
        raise ValueError('discovery probe timeout must be 0.1..3 seconds')
    if not isinstance(settings.get('server_name','multipath.peer'),str) or not settings.get('server_name','multipath.peer'):
        raise ValueError('TLS server name is required')
    for bootstrap in settings.get('bootstrap',[]):
        if not isinstance(bootstrap,dict) or set(bootstrap)-{'address','port','peer_id','interface'}:raise ValueError('invalid authenticated bootstrap')
        ipaddress.IPv4Address(bootstrap['address'])
        if bootstrap['peer_id'] not in peers:raise ValueError('bootstrap peer is not approved')
        if type(bootstrap.get('port',29991)) is not int or not 1024<=bootstrap.get('port',29991)<=65535:raise ValueError('invalid bootstrap port')
        if 'interface' in bootstrap and not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', bootstrap['interface']):
            raise ValueError('invalid bootstrap interface')
    for endpoint in settings.get('routed_endpoints', []):
        if not isinstance(endpoint, dict) or set(endpoint) != {'interface', 'address'}:
            raise ValueError('invalid routed endpoint delegation')
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', endpoint['interface']):
            raise ValueError('invalid routed endpoint interface')
        address = ipaddress.IPv4Address(endpoint['address'])
        if (address.is_private or address.is_link_local or address.is_loopback or
                address.is_multicast or address.is_unspecified):
            raise ValueError('routed endpoint must be a public IPv4 address')


class Discovery:
    def __init__(self, settings, state, event=None):
        self.settings = dict(settings)
        for key in ('ca_file','certificate_file','private_key_file'):
            self.settings[key]=str(Path(settings[key]).expanduser().resolve())
        settings=self.settings
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.identifier = local_id(settings['certificate_file'])
        self.zid = peer_zid(self.identifier)
        self.approved = set(settings['approved_peer_ids'])-{self.identifier}
        self.event = event or (lambda *_: None)
        self.lock = threading.RLock()
        self.candidates = {}
        self.paths = {}
        self.probe_cursor = 0
        self.errors = []
        self.responders = {}
        self.stop = threading.Event()
        self.thread = None
        # Optional root-enrolled management operations reuse certificate
        # verification and the physical-device-bound HTTPS listener.
        self.management = None
        self.tick_stage = 'NOT_STARTED'
        self.last_tick_started = None
        self.last_tick_completed = None
        self.pool = ThreadPoolExecutor(max_workers=4)
        key = Path(settings['private_key_file'])
        if key.stat().st_uid != os.getuid() or key.stat().st_mode & 0o077:
            raise PermissionError('peer private key must be private to this user')
        self.client_tls = ssl.create_default_context(cafile=settings['ca_file'])
        self.client_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.client_tls.load_cert_chain(settings['certificate_file'], settings['private_key_file'])
        self.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.server_tls.verify_mode = ssl.CERT_REQUIRED
        self.server_tls.load_verify_locations(settings['ca_file'])
        self.server_tls.load_cert_chain(settings['certificate_file'], settings['private_key_file'])
        self.servers = {}

    def interfaces(self):
        path = Path(self.settings.get('address_status_file', '/run/multipath-addresses/status.json'))
        data = json.loads(path.read_text())
        if not 0 <= time.time()-data['acquired_at'] <= data['ttl_seconds']:
            raise RuntimeError('physical interface inventory is STALE')
        result = []
        for row in data['interfaces']:
            if not row['carrier']:
                continue
            name = row['interface']
            base = Path('/sys/class/net')/name
            if not (base/'device').exists() and not self.settings.get('allow_virtual_test_interfaces', False):
                continue
            physical = str((base/'device').resolve())
            try:
                physical += ':'+(base/'dev_port').read_text().strip()
            except OSError:
                pass
            for address in row['addresses']:
                if address['family'] != 'inet':
                    continue
                result.append(dict(interface=name, ifindex=socket.if_nametoindex(name),
                    address=address['local'], address_scope=address.get('scope'),
                    physical_id=hashlib.sha256(physical.encode()).hexdigest(),
                    mac=(base/'address').read_text().strip()))
        return result

    def manifest(self):
        from .managed_endpoints import advertised
        interfaces = self.interfaces()
        return dict(peer_id=self.identifier, zid=self.zid,
            interfaces=interfaces, managed_endpoints=advertised(interfaces,
                routed_endpoints=self.settings.get('routed_endpoints', [])),
            https_port=self.settings.get('https_port', 29991),
            acquired_at=time.time(), ttl_seconds=8)

    def start_server(self):
        self.update_servers(self.interfaces())

    def update_servers(self, interfaces):
        eligible={row['interface']:row['ifindex'] for row in interfaces}
        for name,(server,index) in list(self.servers.items()):
            if eligible.get(name)!=index:
                server.shutdown();server.server_close();self.servers.pop(name)
        owner = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *_):
                pass
            def do_POST(self):
                try:
                    identifier = peer_id(self.connection.getpeercert())
                    if identifier not in owner.approved:
                        self.send_error(403); return
                    management = self.path in ('/v1/protocols/capabilities', '/v1/protocols/apply',
                        '/v1/protocols/ports-capabilities', '/v1/protocols/ports-reserve',
                        '/v1/protocols/ports-commit', '/v1/protocols/ports-renew', '/v1/protocols/ports-release', '/v1/protocols/ports-status')
                    if self.path != '/v1/probe' and not (management and owner.management):
                        self.send_error(404); return
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 1 <= length <= (16384 if management else 4096):
                        self.send_error(413); return
                    request = json.loads(self.rfile.read(length))
                    nonce = request['nonce']
                    if not isinstance(nonce, str) or len(nonce) != 64 or any(c not in '0123456789abcdef' for c in nonce):
                        self.send_error(400); return
                    reply = owner.manifest()
                    receiving = self.connection.getsockname()[0]
                    if not any(r['interface']==self.server.physical_interface and r['address']==receiving
                               for r in reply['interfaces']):
                        self.send_error(409);return
                    reply.update(nonce=nonce, observed_client_address=self.client_address[0],
                                 receiving_address=receiving,
                                 receiving_interface=self.server.physical_interface)
                    if management:
                        reply['result'] = owner.management(identifier, self.path.rsplit('/', 1)[-1], request)
                    data = json.dumps(reply).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(data)))
                    self.send_header('Connection', 'close')
                    self.end_headers(); self.wfile.write(data)
                except PermissionError:
                    self.send_error(403)
                except (ValueError, KeyError, OSError):
                    self.send_error(400)
                except Exception:
                    # Do not serialize privileged command stderr/configuration.
                    self.send_error(503)
        class Server(ThreadingHTTPServer):
            daemon_threads = True
            def server_bind(self):
                # Linux permits the initial device binding for an unbound
                # ordinary-user socket on the supported kernels. Fail closed
                # on systems requiring a privileged FD broker; never replace
                # this with a weak-host-model wildcard proof.
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_BINDTODEVICE,
                    self.physical_interface.encode()+b'\0')
                self.socket.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,CONTROL_TOS)
                super().server_bind()
            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(2)
                try:
                    return owner.server_tls.wrap_socket(connection, server_side=True), address
                except BaseException:
                    connection.close(); raise
        for name,index in eligible.items():
            if name in self.servers:continue
            server=Server(('0.0.0.0',self.settings.get('https_port',29991)),Handler,bind_and_activate=False)
            server.physical_interface=name
            try:server.server_bind();server.server_activate()
            except BaseException:server.server_close();raise
            self.servers[name]=(server,index)
            threading.Thread(target=server.serve_forever,daemon=True).start()

    def probe(self, interface, address, port, expected_zid=None, expected_peer=None):
        # IPv4LL is scoped to its physical NIC. Source binding plus Linux's
        # SO_BINDTODEVICE prevents an overlapping /16 or default management
        # route from silently selecting another interface.
        ipaddress.IPv4Address(address)
        nonce = secrets.token_hex(32)
        started = time.monotonic()
        connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        connection.settimeout(self.settings.get('probe_timeout_seconds', 1))
        connection.setsockopt(socket.SOL_SOCKET,socket.SO_BINDTODEVICE,interface['interface'].encode()+b'\0')
        connection.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,CONTROL_TOS)
        connection.bind((interface['address'], 0))
        try:
            connection.connect((address, port))
            with self.client_tls.wrap_socket(connection, server_hostname=self.settings.get('server_name', 'multipath.peer')) as tls:
                identifier = peer_id(tls.getpeercert())
                if identifier not in self.approved or expected_peer is not None and identifier != expected_peer:
                    raise PermissionError('certificate PeerID is not approved for this candidate')
                if expected_zid is not None and peer_zid(identifier) != expected_zid:
                    raise PermissionError('HELLO ZID is not the certificate-bound peer')
                body = json.dumps(dict(nonce=nonce)).encode()
                tls.sendall(b'POST /v1/probe HTTP/1.1\r\nHost: multipath.peer\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body)
                from http.client import HTTPResponse
                response = HTTPResponse(tls); response.begin()
                if response.status != 200:
                    raise PermissionError('authenticated peer refused the probe')
                raw = response.read(65537)
                if len(raw) > 65536:
                    raise ValueError('peer manifest exceeds the size limit')
                manifest = json.loads(raw)
                if manifest.get('nonce') != nonce or manifest.get('peer_id') != identifier:
                    raise PermissionError('peer identity/nonce mismatch')
                if manifest.get('observed_client_address') != interface['address'] and ipaddress.ip_address(address).is_link_local:
                    raise PermissionError('direct Link-Local path changed its source')
                remote = next((r for r in manifest['interfaces'] if r['address'] == manifest.get('receiving_address')
                    and r['interface']==manifest.get('receiving_interface')), None)
                if remote is None:
                    raise ValueError('receiving interface is absent from the authenticated inventory')
                from .managed_endpoints import remote_candidates
                now = time.time()
                key = (interface['ifindex'], interface['address'], address, port)
                row = dict(peer_id=identifier, local=interface, remote=remote,
                    remote_address=address, port=port, acquired_at=now,
                    expires_at=now+AUTHENTICATED_PATH_LEASE_SECONDS,
                    state='AUTHENTICATED_BIDIRECTIONAL', tls_http_roundtrip_ms=(time.monotonic()-started)*1000,
                    remote_managed_endpoints=remote_candidates(manifest, remote['physical_id'], now),
                    vpn_path_validation='UNMEASURED', ros_delivery='UNMEASURED')
                with self.lock:
                    previous = self.paths.get(key)
                    self.paths[key] = row
                    if not previous or previous['state'] != row['state']:
                        self.event('authenticated_path', row)
                    # Authenticated bootstrap/gossip may reveal routed IPs;
                    # each is still only a candidate until separately probed.
                    for remote in manifest['interfaces'][:64]:
                        ipaddress.IPv4Address(remote['address'])
                        candidate_key=(remote['address'], manifest['https_port'])
                        previous=self.candidates.get(candidate_key,{})
                        if not previous and len(self.candidates)>=64:continue
                        self.candidates[candidate_key] = dict(previous, peer_id=identifier,
                            zid=peer_zid(identifier), expires_at=now+30,
                            provenance=previous.get('provenance','authenticated_manifest'))
                return row
        finally:
            connection.close()

    def responder(self, interfaces):
        self.update_servers(interfaces)
        groups = {name: [r for r in interfaces if r['interface'] == name]
                  for name in sorted({r['interface'] for r in interfaces})}
        for name in list(self.responders):
            rows = groups.get(name, [])
            signature = tuple(sorted((r['ifindex'], r['address']) for r in rows))
            old = self.responders[name]
            if old['signature'] != signature or old['process'].poll() is not None:
                self.stop_responder(name)
        for name, rows in groups.items():
            if name not in self.responders:
                self.start_responder(name, rows)

    def start_responder(self, name, interfaces):
        settings = self.settings
        config = dict(mode='peer', id=self.zid,
            listen=dict(endpoints=['tls/'+r['address']+':'+str(settings.get('scout_port', 29990)) for r in interfaces]),
            connect=dict(endpoints=[]),
            scouting=dict(multicast=dict(enabled=True,
                interface=name,
                autoconnect=[], listen=True), gossip=dict(enabled=False)),
            access_control=dict(enabled=True, default_permission='deny', rules=[], subjects=[], policies=[]),
            transport=dict(shared_memory=dict(enabled=False), link=dict(tls=dict(
                root_ca_certificate=settings['ca_file'], listen_private_key=settings['private_key_file'],
                listen_certificate=settings['certificate_file'], enable_mtls=True,
                verify_name_on_connect=True))))
        path = self.state/('scout-responder-'+name+'.json')
        path.write_text(json.dumps(config)); path.chmod(0o600)
        env = _program_environment(settings, dict(os.environ, ZENOH_ROUTER_CONFIG_URI=str(path),
                                                   RMW_MULTIPATH_SCOUT_SOURCE_BIND='1'))
        for key in ('RMW_MULTIPATH_ROUTER_CONTROL_SOCKET', 'RMW_MULTIPATH_STRICT_LINKS', 'RMW_MULTIPATH_CLASS_LINKS'):
            env.pop(key, None)
        stream = (self.state/('scout-responder-'+name+'.log')).open('a')
        process = subprocess.Popen(_program(settings, 'rmw_zenohd_core'),
            env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        self.responders[name] = dict(process=process, stream=stream,
            signature=tuple(sorted((r['ifindex'], r['address']) for r in interfaces)))

    def scout(self, interface):
        config = dict(scouting=dict(multicast=dict(enabled=True, interface=interface,
            autoconnect=[], listen=False), gossip=dict(enabled=False)))
        path = self.state/('scout-'+interface+'.json')
        path.write_text(json.dumps(config)); path.chmod(0o600)
        process = subprocess.run(_program(self.settings, 'multipath_scout')+[str(path), '600'],
            capture_output=True, text=True, timeout=5,
            env=_program_environment(self.settings, dict(os.environ, RMW_MULTIPATH_SCOUT_SOURCE_BIND='1')))
        if process.returncode:
            raise RuntimeError('official Zenoh Scout failed: '+process.stderr[-500:])
        now = time.time()
        for line in process.stdout.splitlines():
            if not line.startswith('HELLO='):
                continue
            hello = json.loads(line[6:])
            if hello['zid'] == self.zid:
                continue
            if hello['zid'] not in {peer_zid(p) for p in self.approved}:continue
            for locator in hello['locators'][:64]:
                parsed = urlsplit(locator.replace('tls/', 'tls://', 1).split('?')[0].split('#')[0])
                if parsed.scheme != 'tls' or not parsed.hostname:
                    continue
                ipaddress.IPv4Address(parsed.hostname)
                with self.lock:
                    key=(parsed.hostname,self.settings.get('https_port',29991))
                    if key not in self.candidates and len(self.candidates)>=64:continue
                    self.candidates[(parsed.hostname, self.settings.get('https_port', 29991))] = dict(
                        zid=hello['zid'], observed_interface=interface, expires_at=now+15,
                        provenance='official_zenoh_scouting', authenticated=False)

    def tick(self):
        self.last_tick_started = time.time()
        self.tick_stage = 'INTERFACES'
        interfaces = self.interfaces()
        self.tick_stage = 'RESPONDER'
        self.responder(interfaces)
        self.tick_stage = 'SCOUTING'
        if self.settings.get('multicast', True):
            futures = [self.pool.submit(self.scout, name) for name in sorted({r['interface'] for r in interfaces})]
            for future in futures:
                future.result()
        now = time.time()
        with self.lock:
            self.candidates = {k: v for k, v in self.candidates.items() if v['expires_at'] > now}
            candidates=dict(self.candidates)
        for bootstrap in self.settings.get('bootstrap', []):
            candidates[(bootstrap['address'], bootstrap.get('port', 29991))] = dict(
                peer_id=bootstrap['peer_id'],
                **({'bound_interface':bootstrap['interface']} if bootstrap.get('interface') else {}))
        planned = []
        for interface in interfaces:
            for (address, port), candidate in candidates.items():
                if candidate.get('bound_interface') not in (None, interface['interface']):
                    continue
                planned.append((interface,address,port,candidate))
        # Bound work from unauthenticated HELLOs. Refresh established physical
        # pairs first; rotate remaining candidates without an unbounded queue.
        selected=[];seen=set()
        with self.lock:
            for item in planned:
                interface,address,port,_=item
                row=self.paths.get((interface['ifindex'],interface['address'],address,port))
                if not row:continue
                pair=(row['local']['physical_id'],row['remote']['physical_id'])
                if pair not in seen and len(selected)<8:
                    selected.append(item);seen.add(pair)
        if planned:
            for offset in range(len(planned)):
                item=planned[(self.probe_cursor+offset)%len(planned)]
                if item not in selected:selected.append(item)
                if len(selected)>=16:break
            self.probe_cursor=(self.probe_cursor+8)%len(planned)
        probes=[self.pool.submit(self.probe,i,a,p,c.get('zid'),c.get('peer_id')) for i,a,p,c in selected]
        self.tick_stage = 'AUTHENTICATING'
        for future in probes:
            try:
                future.result()
            except (OSError, ValueError, PermissionError):
                pass  # Unreachable/untrusted candidates never become paths.
        with self.lock:
            for row in self.paths.values():
                if row['expires_at']<time.time() and row['state']!='STALE':
                    row['state']='STALE';self.event('authenticated_path_expired',row)
            self.paths=dict(sorted(self.paths.items(),key=lambda item:item[1]['acquired_at'],reverse=True)[:256])
        self.tick_stage = 'IDLE'
        self.last_tick_completed = time.time()
        return self.status()

    def status(self):
        now = time.time()
        with self.lock:
            rows = [dict(row, state=row['state'] if row['expires_at'] > now else 'STALE') for row in self.paths.values()]
            return dict(peer_id=self.identifier, zid=self.zid, observed_at=now, expires_at=now+8,
                candidates=[dict(address=address, port=port, **row) for (address, port), row in self.candidates.items() if row['expires_at'] > now],
                paths=rows, errors=self.errors[-20:],
                worker=dict(stage=self.tick_stage, last_started_at=self.last_tick_started,
                            last_completed_at=self.last_tick_completed,
                            alive=bool(self.thread and self.thread.is_alive())))

    def stop_responder(self, name=None):
        for key in list(self.responders) if name is None else [name]:
            resource = self.responders.pop(key)
            process = resource['process']
            import signal
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGINT)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL); process.wait()
            resource['stream'].close()

    def start(self):
        self.start_server()
        def run():
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception as error:
                    with self.lock:
                        self.errors=(self.errors+[dict(at=time.time(), error=str(error))])[-20:]
                self.stop.wait(2)
        self.thread = threading.Thread(target=run, daemon=True); self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=15)
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.stop_responder()
        for server,_ in self.servers.values():
            server.shutdown();server.server_close()
        self.servers.clear()
