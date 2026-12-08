"""Root-delegated protocol selectors; no algorithms or credentials on the API.

The peer's existing mutual TLS service carries bounded selections. Changes can
restart only the enrolled transport units; ROS processes are outside its scope.
Configuration readback is deliberately separate from delivery measurements.
"""
import configparser
import copy
import hashlib
import json
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import threading
import time

from .omr_links import Links, root_file
from .peer_discovery import peer_id

FIELDS = ('scheduler', 'congestion_control')
PROTOCOLS = ('mptcp', 'mpquic')


def selection(value, complete=False):
    if not isinstance(value, dict) or set(value)-set(PROTOCOLS):
        raise ValueError('invalid common protocol selectors')
    if complete and set(value) != set(PROTOCOLS):
        raise ValueError('both common protocols are required')
    for settings in value.values():
        if not isinstance(settings, dict) or set(settings)-set(FIELDS):
            raise ValueError('invalid protocol setting')
        if complete and set(settings) != set(FIELDS):
            raise ValueError('complete protocol settings are required')
        if any(not isinstance(v, str) or not re.fullmatch(r'[a-z0-9_]{1,32}', v)
               for v in settings.values()):
            raise ValueError('invalid protocol selector')
    return copy.deepcopy(value)


def validate_choices(wanted, caps):
    wanted = selection(wanted, True)
    for protocol, settings in wanted.items():
        for key, value in settings.items():
            values = caps[protocol]['schedulers' if key == 'scheduler' else 'congestion_controls']
            if value not in values:
                raise ValueError('unavailable '+protocol+' '+key+': '+value)
    return wanted


def revision(selected):
    return hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()


def mqvpn_capabilities(binary):
    root_file(binary)
    p = subprocess.run([str(binary), '--help'], capture_output=True, text=True, timeout=5)
    if p.returncode not in (0, 1):
        raise RuntimeError('MQVPN capabilities could not be read')
    help_text = p.stdout+p.stderr
    result = dict(status='FRESH')
    for flag, key in [('scheduler', 'schedulers'), ('cc', 'congestion_controls')]:
        match = re.search(r'--'+flag+r'\s+([a-z0-9_|]+)', help_text)
        if not match:
            raise RuntimeError('MQVPN does not advertise '+flag)
        result[key] = match.group(1).split('|')
    return result


def read_multipath(path):
    # These are selectors only. Never return the rest of the private INI file.
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(root_file(path, True).read_text())
    result = dict(scheduler=parser.get('Multipath', 'Scheduler', fallback=''),
                  congestion_control=parser.get('Multipath', 'CC', fallback=''))
    return selection(dict(mpquic=result))['mpquic']


def effective_mqvpn(base, override, destination):
    """Called by the root server launcher into its private RuntimeDirectory."""
    source = root_file(base, True).read_text()
    settings = json.loads(root_file(override, True).read_text()) if Path(override).exists() else {}
    values = selection(settings).get('mpquic', {})
    # The native reader permits repeated sections (as does OMR's generator).
    # Append just the overrides and leave unrelated INI dialect/credentials intact.
    if values:
        source += '\n[Multipath]\n'+''.join(
            ('Scheduler' if k == 'scheduler' else 'CC')+' = '+v+'\n'
            for k, v in values.items())
    # MPQUIC WLB may deliver the datagrams of one inner Zenoh/QUIC sample on
    # paths with different RTTs.  MQVPN negotiates this bounded receive-side
    # reorder window end-to-end; it is a no-op unless the client enables it as
    # well.  Appending a section is supported by MQVPN and deliberately makes
    # the owned runtime value win over a stale value in the private base file.
    # A 50 ms / 1024-packet window loses complete camera samples when WLB
    # stripes their fragments over links with different service times.  The
    # larger bounded window was verified with 50 KiB Best Effort samples over
    # three physical paths; it also leaves room for a higher-latency cellular
    # path without changing the ROS QoS or making datagrams reliable.
    source += ('\n[Reorder]\nEnabled = true\n'
               'MaxWaitMs = 500\nCapPackets = 8192\n')
    path = Path(destination)
    path.write_text(source); path.chmod(0o600)
    return str(path)


class ServerProtocols:
    def __init__(self, worker, settings):
        required = {'writers', 'shared_server_profile', 'shadowsocks_unit', 'override_file'}
        if worker.profile['role'] != 'server' or not worker.profile.get('mptcp') or not worker.profile.get('vpn_control_port') or not required <= set(settings) or set(settings)-required-{'ports'}:
            raise ValueError('invalid server protocol delegation')
        if not isinstance(settings['writers'], list) or not settings['writers'] or not set(
                settings['writers']) <= worker.discovery.approved:
            raise ValueError('protocol writers must be approved certificate peers')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+\.service', settings['shadowsocks_unit']):
            raise ValueError('invalid delegated transport unit')
        self.worker = worker; self.settings = settings; self.lock = threading.RLock()
        self.shared = json.loads(root_file(settings['shared_server_profile'], True).read_text())
        if self.shared.get('protocol_overrides') != settings['override_file']:
            raise ValueError('server launcher must enroll the same protocol override file')
        self.override = Path(settings['override_file'])
        if self.override.parent.resolve() != worker.state.resolve():
            raise ValueError('protocol overrides must stay inside the peer state directory')
        if self.override.exists():
            selection(json.loads(root_file(self.override, True).read_text()))
        self.journal = worker.state/'protocol-transaction.json'
        self.error = None
        self.ports = None
        if settings.get('ports'):
            from .port_control import ServerPorts
            self.ports = ServerPorts(worker, settings['ports'])
        if self.journal.exists():
            transaction = json.loads(root_file(self.journal, True).read_text())
            if transaction.get('status') in ('APPLYING', 'ROLLBACK_FAILED'):
                try:
                    wanted = validate_choices(transaction['before'], self.capabilities())
                    self._install(wanted); self._units(PROTOCOLS)
                    if self.capabilities()['selected'] != wanted:
                        raise RuntimeError('recovery readback differs')
                    transaction['status'] = 'RECOVERED_AFTER_INTERRUPTION'
                except Exception:
                    transaction['status'] = 'ROLLBACK_FAILED'
                    self.error = transaction['status']
                Links._write(self.journal, transaction, 0o600)

    def capabilities(self):
        execute = self.worker.transport_command
        selected = {}
        scheduler = execute('cat', '/proc/sys/net/mptcp/scheduler').strip()
        selected['mptcp'] = dict(scheduler=scheduler,
            congestion_control=execute('cat', '/proc/sys/net/ipv4/tcp_congestion_control').strip())
        try:
            schedulers = execute('cat', '/proc/sys/net/mptcp/available_schedulers').split()
            scheduler_source = 'Kernel available_schedulers'
        except subprocess.CalledProcessError:
            # Some supported Ubuntu kernels expose the selected scheduler but
            # no enumeration sysctl. Only the observed current selection is
            # known usable there; do not invent names from another kernel.
            execute('test', '!', '-e', '/proc/sys/net/mptcp/available_schedulers')
            schedulers = [scheduler]
            scheduler_source = 'Current kernel scheduler only; enumeration unavailable'
        mptcp = dict(status='FRESH', schedulers=schedulers,
            scheduler_provenance=scheduler_source,
            congestion_controls=execute('cat', '/proc/sys/net/ipv4/tcp_available_congestion_control').split())
        mpquic = mqvpn_capabilities(self.shared['binary'])
        selected['mpquic'] = read_multipath(self.shared['configuration'])
        override = json.loads(root_file(self.override, True).read_text()) if self.override.exists() else {}
        selected['mpquic'].update(override.get('mpquic', {}))
        validate_choices(selected, dict(mptcp=mptcp, mpquic=mpquic))
        port = self.worker.profile['mptcp']['port']
        sockets = execute('ss', '-H', '-tin', 'state', 'established', 'sport = :'+str(port))
        algorithms = [line.split()[0] for line in sockets.splitlines()
                      if line.split() and line.split()[0] in mptcp['congestion_controls']]
        mptcp['established_tcp_congestion_controls'] = sorted(set(algorithms))
        mptcp['established_tcp_observations'] = len(algorithms)
        return dict(mptcp=mptcp, mpquic=mpquic, selected=selected,
            revision=revision(selected), observed_at=time.time(), ttl_seconds=10,
            error=self.error, delivery='UNMEASURED',
            restart_scope='Protocol changes can restart shared MQVPN or MPTCP proxies, never ROS applications')

    def _units(self, protocols):
        for protocol in protocols:
            unit = ('multipath-mqvpn-auto-server.service' if protocol == 'mpquic'
                    else self.settings['shadowsocks_unit'])
            subprocess.run(['systemctl', 'restart', unit], check=True,
                capture_output=True, text=True, timeout=15)
            subprocess.run(['systemctl', 'is-active', '--quiet', unit], check=True, timeout=5)

    def _install(self, selected):
        for key, sysctl in [('scheduler', 'net.mptcp.scheduler'),
                           ('congestion_control', 'net.ipv4.tcp_congestion_control')]:
            self.worker.transport_command('sysctl', '-q', '-w', sysctl+'='+selected['mptcp'][key])
        Links._write(self.override, selected, 0o600)

    def dispatch(self, identifier, operation, request):
        if identifier not in self.settings['writers']:
            raise PermissionError('peer is not enrolled as a protocol writer')
        if operation.startswith('ports-'):
            if not self.ports: raise ValueError('port management is not root-enrolled')
            return self.ports.dispatch(identifier, operation, request)
        with self.lock:
            before = self.capabilities()
            if operation == 'capabilities':
                if set(request) != {'nonce'}:
                    raise ValueError('unsupported capabilities request')
                return before
            if set(request) != {'nonce', 'protocols', 'revision'}:
                raise ValueError('unsupported protocol request')
            wanted = validate_choices(request['protocols'], before)
            changed = [p for p in PROTOCOLS if wanted[p] != before['selected'][p]]
            if not changed:
                return dict(before, changed=False, applications_restarted=False)
            if request['revision'] != before['revision']:
                raise ValueError('protocol revision changed; refresh before editing')
            transaction = dict(status='APPLYING', before=before['selected'], wanted=wanted,
                writer=identifier, started_at=time.time())
            Links._write(self.journal, transaction, 0o600)
            try:
                self._install(wanted); self._units(changed)
                after = self.capabilities()
                if after['selected'] != wanted:
                    raise RuntimeError('server protocol readback differs from the selection')
                transaction['status'] = 'COMMITTED'; self.error = None
                Links._write(self.journal, transaction, 0o600)
                return dict(after, changed=True, restarted_protocols=changed, applications_restarted=False)
            except Exception as error:
                try:
                    self._install(before['selected']); self._units(changed)
                    if self.capabilities()['selected'] != before['selected']:
                        raise RuntimeError('rollback readback mismatch')
                    transaction['status'] = 'ROLLED_BACK'
                except Exception:
                    transaction['status'] = 'ROLLBACK_FAILED'
                self.error = transaction['status']
                Links._write(self.journal, transaction, 0o600)
                raise RuntimeError('server protocol apply failed; '+transaction['status']) from error


class ClientProtocols:
    def __init__(self, settings, links, state):
        if set(settings) != {'peer_profile', 'peer_status'}:
            raise ValueError('invalid client protocol delegation')
        self.profile = json.loads(root_file(settings['peer_profile'], True).read_text())
        if self.profile['role'] != 'client':
            raise ValueError('protocol coordinator requires the enrolled client profile')
        discovery = self.profile['discovery']
        self.approved = set(discovery['approved_peer_ids'])
        self.peer = self.profile.get('transport_peer_id')
        if self.peer is None and len(self.approved) == 1:
            self.peer = next(iter(self.approved))
        if self.peer not in self.approved:
            raise ValueError('protocol control requires one approved transport peer')
        self.tls = ssl.create_default_context(cafile=str(root_file(discovery['ca_file'], True)))
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(str(root_file(discovery['certificate_file'], True)),
                                str(root_file(discovery['private_key_file'], True)))
        self.server_name = discovery.get('server_name', 'multipath.peer')
        self.status_file = settings['peer_status']; self.links = links
        self.state = Path(state); self.cache = None
        self.journal = self.state/'protocol-transaction.json'
        self.recovering = False

    def remote(self, operation, value=None):
        data = json.loads(root_file(self.status_file).read_text()); now = time.time()
        if not 0 <= now-data['acquired_at'] <= min(data['ttl_seconds'], 10):
            raise RuntimeError('protocol peer paths are STALE')
        rows = [r for r in data['paths'] if r['state'] == 'AUTHENTICATED_BIDIRECTIONAL'
                and r['expires_at'] > now and r['peer_id'] == self.peer]
        for row in rows:
            connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                connection.settimeout(25)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE,
                                      row['local']['interface'].encode()+b'\0')
                connection.bind((row['local']['address'], 0))
                connection.connect((row['remote_address'], row['port']))
                nonce = secrets.token_hex(32)
                with self.tls.wrap_socket(connection, server_hostname=self.server_name) as tls:
                    if peer_id(tls.getpeercert()) != row['peer_id'] or row['peer_id'] not in self.approved:
                        raise PermissionError('protocol peer certificate mismatch')
                    body = json.dumps(dict(value or {}, nonce=nonce)).encode()
                    tls.sendall(('POST /v1/protocols/'+operation+' HTTP/1.1\r\nHost: multipath.peer\r\n'
                        'Connection: close\r\nContent-Type: application/json\r\nContent-Length: '+str(len(body))+
                        '\r\n\r\n').encode()+body)
                    from http.client import HTTPResponse
                    response = HTTPResponse(tls); response.begin(); raw = response.read(65537)
                    if response.status != 200 or len(raw) > 65536:
                        raise RuntimeError('authenticated protocol operation failed (HTTP '+str(response.status)+')')
                    result = json.loads(raw)
                    if result.get('peer_id') != row['peer_id'] or result.get('nonce') != nonce:
                        raise PermissionError('protocol response identity/nonce mismatch')
                    return result['result']
            except (OSError, ValueError, RuntimeError):
                if len(rows) == 1 or row is rows[-1]:
                    raise
            finally:
                connection.close()
        raise RuntimeError('no fresh authenticated path to the protocol controller')

    def local(self, operation, protocols=None, expected=None):
        request = dict(operation=operation)
        if protocols is not None:
            request['protocols'] = protocols
        if expected is not None:
            request['expected'] = expected
        p = subprocess.run(self.links.ssh+['/usr/libexec/rmw-multipath/protocols'],
            input=json.dumps(request), capture_output=True, text=True, timeout=25, check=True)
        result = json.loads(p.stdout)
        if not result.get('ok'):
            raise RuntimeError('OMR protocol operation failed')
        return result

    def capabilities(self):
        if not self.recovering and self.journal.exists():
            transaction = json.loads(root_file(self.journal, True).read_text())
            if transaction.get('status') in ('APPLYING', 'ROLLBACK_FAILED'):
                self.recovering = True
                try:
                    self.restore(transaction['before'])
                    transaction['status'] = 'RECOVERED_AFTER_INTERRUPTION'
                    Links._write(self.journal, transaction, 0o600)
                finally:
                    self.recovering = False
        local = self.local('capabilities'); remote = self.remote('capabilities')
        result = dict(protocol_common_settings=True, selected=local['selected'],
            peer_selected=remote['selected'], observed_at=time.time(), ttl_seconds=10,
            delivery='UNMEASURED', restart_scope=remote['restart_scope'])
        for protocol in PROTOCOLS:
            result[protocol] = dict(status='FRESH', **{key: sorted(set(local[protocol][key]) &
                set(remote[protocol][key])) for key in ('schedulers', 'congestion_controls')})
        result['mptcp']['peer_established_tcp_congestion_controls'] = remote['mptcp'].get(
            'established_tcp_congestion_controls')
        self.cache = dict(local=local, remote=remote, common=result)
        return result

    def validate(self, value):
        value = selection(value)
        caps = self.capabilities()
        wanted = copy.deepcopy(caps['selected'])
        for protocol, settings in value.items():
            wanted[protocol].update(settings)
        return validate_choices(wanted, caps)

    def snapshot(self):
        self.capabilities()
        return {k:copy.deepcopy(self.cache[k]['selected']) for k in ('local', 'remote')}

    def restore(self, before, expected=None):
        if set(before) != {'local', 'remote'}:
            raise ValueError('invalid common protocol rollback snapshot')
        failures = []
        for side in ('local', 'remote'):
            try:
                wanted = selection(before[side], True)
                current = self.local('capabilities') if side == 'local' else self.remote('capabilities')
                if current['selected'] == wanted:
                    continue
                if expected is not None and current['selected'] != expected:
                    raise RuntimeError('concurrent protocol edit; refusing to overwrite it')
                if side == 'local':
                    restored = self.local('apply', wanted, current['selected'])
                else:
                    restored = self.remote('apply', dict(protocols=wanted, revision=current['revision']))
                if restored['selected'] != wanted:
                    raise RuntimeError('rollback differs')
            except Exception:
                failures.append(side)
        if failures:
            raise RuntimeError('common protocol rollback failed: '+', '.join(failures))
        Links._write(self.journal, dict(status='RESTORED', restored=before, at=time.time()), 0o600)

    def apply(self, value):
        wanted = self.validate(value); before = copy.deepcopy(self.cache)
        changed = any(wanted != before[k]['selected'] for k in ('local', 'remote'))
        if not changed:
            return dict(changed=False, applications_restarted=False)
        transaction = dict(status='APPLYING', wanted=wanted,
            before={k:before[k]['selected'] for k in ('local', 'remote')}, started_at=time.time())
        Links._write(self.journal, transaction, 0o600)
        try:
            self.remote('apply', dict(protocols=wanted, revision=before['remote']['revision']))
            local = self.local('apply', wanted, before['local']['selected'])
            if local['selected'] != wanted:
                raise RuntimeError('OMR common protocol readback mismatch')
            transaction['status'] = 'COMMITTED'; Links._write(self.journal, transaction, 0o600)
            return dict(changed=True, applications_restarted=False,
                delivery='UNMEASURED', selected=wanted)
        except Exception as error:
            try:
                self.restore(transaction['before'], expected=wanted); transaction['status'] = 'ROLLED_BACK'
            except Exception:
                transaction['status'] = 'ROLLBACK_FAILED'
            Links._write(self.journal, transaction, 0o600)
            raise RuntimeError('common protocol apply failed; '+transaction['status']) from error
