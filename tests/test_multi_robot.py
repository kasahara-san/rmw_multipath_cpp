"""One control PC serving several robots over shared physical networks."""
import importlib.util
import json
from pathlib import Path
import sys
import threading
import time

import json5
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath import omr_shared, protocol_control as pc  # noqa: E402
from multipath.config import validate  # noqa: E402
from multipath.peer_network import PeerNetwork  # noqa: E402
from multipath.router import generate  # noqa: E402

ROBOT_A = '11111111-1111-4111-8111-111111111111'
ROBOT_B = '22222222-2222-4222-8222-222222222222'
TRANSPORTS = {
    ROBOT_A: dict(udp_port=41001, vpn_control_port=41001, input_interface='mpqa', source_network='10.248.0.0/29'),
    ROBOT_B: dict(udp_port=42002, vpn_control_port=42002, input_interface='mpqb', source_network='10.248.0.8/29'),
}


def provision_module():
    spec = importlib.util.spec_from_file_location('provision', ROOT / 'bringup/provision-omr-server.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def path(peer, local, remote, local_address, remote_address, now):
    return dict(peer_id=peer, state='AUTHENTICATED_BIDIRECTIONAL', acquired_at=now, expires_at=now + 8,
                local=dict(physical_id=local, interface='mp' + local, address=local_address),
                remote=dict(physical_id=remote, interface='eth0', address=remote_address),
                remote_managed_endpoints=[dict(provider='omr_client', address=remote_address,
                                               expires_at=now + 8)])


def server(tmp_path, transports=TRANSPORTS):
    worker = PeerNetwork.__new__(PeerNetwork)
    worker.profile = dict(role='server', l2_status=str(tmp_path / 'l2.json'))
    worker.transport_peer = None
    worker.transport_peers = transports
    now = time.time()
    (tmp_path / 'l2.json').write_text(json.dumps(dict(acquired_at=now, ttl_seconds=8, links=[
        dict(interface='mesh0', guest_interface='mpmesh0', carrier=True, namespace_leader=12,
             guest_addresses=['169.254.1.1']),
        dict(interface='wifi0', guest_interface='mpwifi0', carrier=True, namespace_leader=12,
             guest_addresses=['169.254.2.1'])])))
    return worker, now


def test_one_shared_nic_carries_a_path_to_every_robot(tmp_path, monkeypatch):
    import multipath.peer_network as module
    monkeypatch.setattr(module, 'root_file', lambda p, *args: Path(p))
    worker, now = server(tmp_path)
    status = dict(paths=[
        path(ROBOT_A, 'mesh0', 'a-mesh', '169.254.1.1', '169.254.10.1', now),
        path(ROBOT_B, 'mesh0', 'b-mesh', '169.254.1.1', '169.254.20.1', now),
        path(ROBOT_B, 'wifi0', 'b-wifi', '169.254.2.1', '169.254.20.2', now),
        # A second remote NIC of robot A behind the same local NIC is not a
        # second path for robot A (one local NIC carries one path per robot).
        path(ROBOT_A, 'mesh0', 'a-other', '169.254.1.1', '169.254.10.9', now - 1),
        # Unknown certificates never get a path.
        path('33333333-3333-4333-8333-333333333333', 'mesh0', 'x', '169.254.1.1', '169.254.30.1', now),
    ])
    for row in status['paths']:
        row['local']['interface'] = row['local']['physical_id']
    selected = worker.selections(status)
    assert [(r['peer_id'], r['parent_interface'], r['port']) for r in selected] == [
        (ROBOT_A, 'mesh0', 41001), (ROBOT_B, 'mesh0', 42002), (ROBOT_B, 'wifi0', 42002)]
    # MPTCP endpoints stay one per local NIC.
    assert [r['local_physical_id'] for r in PeerNetwork.local_endpoints(selected)] == ['mesh0', 'wifi0']
    management = worker.management_paths(status, selected)
    assert {r['peer_id'] for r in management} == {ROBOT_A, ROBOT_B}


def test_transport_peers_must_be_approved_and_distinct():
    with pytest.raises(ValueError, match='approved'):
        PeerNetwork._transport_peers(TRANSPORTS, {ROBOT_A})
    duplicate = {ROBOT_A: TRANSPORTS[ROBOT_A], ROBOT_B: dict(TRANSPORTS[ROBOT_B], udp_port=41001)}
    with pytest.raises(ValueError, match='udp_port'):
        PeerNetwork._transport_peers(duplicate, {ROBOT_A, ROBOT_B})
    assert PeerNetwork._transport_peers(TRANSPORTS, {ROBOT_A, ROBOT_B}) == TRANSPORTS


def test_application_forwarding_is_admitted_per_robot_tunnel(tmp_path):
    worker = PeerNetwork.__new__(PeerNetwork)
    worker.transport_peers = TRANSPORTS
    worker.protocols = None
    worker.state = tmp_path
    worker.profile = dict(firewall_forward=dict(family='inet', table='rmw_omr', chain='forward',
        output_interface='host0', destination='10.249.0.1', ports=[28000, 28001]))
    scripts = []

    class L2:
        def leader(self):
            return 12, 500

        def nft(self, leader, *args, input=None):
            if input is not None:
                scripts.append(input)
                return ''
            if args[-1] == 'multipath_application_forward' and not scripts:
                raise __import__('subprocess').CalledProcessError(1, 'nft')
            return json.dumps(dict(nftables=[]))

    worker.l2 = L2()
    import multipath.peer_network as module
    original = module.root_file
    module.root_file = lambda p, *args: Path(p)
    try:
        worker.server_forwarding({ROBOT_B})
    finally:
        module.root_file = original
    script = scripts[0]
    assert 'iifname "mpqb"' in script and 'ip saddr 10.248.0.8/29' in script
    assert 'mpqa' not in script


def test_backend_reads_only_its_own_robot(tmp_path, monkeypatch):
    now = time.time()
    status = tmp_path / 'peer.json'
    status.write_text(json.dumps({
        'acquired_at': now, 'ttl_seconds': 10,
        'selected_paths': [dict(peer_id=ROBOT_A, expires_at=now + 5),
                           dict(peer_id=ROBOT_B, expires_at=now + 5),
                           dict(peer_id=ROBOT_B, expires_at=now + 5)],
        'peer_management_paths': [],
        'shared_mqvpn_by_peer': {
            ROBOT_A: {'status': 'FRESH', 'expires_at': now + 5,
                      'value': {'get_status': {'ok': True, 'clients': []}}},
            ROBOT_B: {'status': 'FRESH', 'expires_at': now + 5,
                      'value': {'get_status': {'ok': True, 'clients': [
                          {'paths': [{'state_label': 'active'}, {'state_label': 'active'}]}]}}}}}))
    monkeypatch.setattr(omr_shared, 'root_file', lambda p, *args: Path(p))
    obj = omr_shared.OMRShared.__new__(omr_shared.OMRShared)
    obj.role = 'server'
    obj.transport_peer = ROBOT_B
    obj.config = {'peer_status': str(status), 'port_management': False}
    obj.state = tmp_path
    obj.request = {'classes': {}}
    obj.last_error = None
    obj.applied = {'uses_mpquic': True}
    result = obj.status()
    assert len(result['authenticated_candidates']) == 2
    assert result['native_mpquic']['active_paths'] == 2
    obj.transport_peer = ROBOT_A
    assert obj.status()['state'] == 'WAITING_FOR_VPN'


def test_control_backend_starts_with_its_robot_peer_id(tmp_path, monkeypatch):
    # A control backend of a multi-robot setup is enrolled with the PeerID of
    # its robot; constructing it must accept that (regression: the check used
    # a name that a later local import shadowed, so the backend never started).
    profile = {'omr_shared': {
        'l2_profile': str(tmp_path / 'server-l2.json'), 'peer_status': str(tmp_path / 'peer.json'),
        'destination': '10.200.0.1', 'local_address': '10.249.0.1', 'ports': [28000, 28001],
        'uplink_interface': 'br-rmw-omrs', 'gateway': '10.249.0.2', 'route_table': 24722,
        'rule_priority': 24723, 'mptcp': True, 'role': 'server', 'transport_peer_id': ROBOT_B}}
    monkeypatch.setattr(omr_shared, 'root_file', lambda p, *args: Path(p))
    obj = omr_shared.OMRShared(profile, tmp_path)
    assert obj.transport_peer == ROBOT_B
    profile['omr_shared']['transport_peer_id'] = 'robot-b'
    with pytest.raises(ValueError):
        omr_shared.OMRShared(profile, tmp_path)


def test_each_robot_changes_only_its_own_mqvpn_server(tmp_path):
    worker = pc.ServerProtocols.__new__(pc.ServerProtocols)
    worker.settings = dict(writers=[ROBOT_A, ROBOT_B], shadowsocks_unit='multipath-ss-auto-server.service')
    worker.lock = threading.RLock(); worker.error = None; worker.ports = None
    worker.instances = {
        ROBOT_A: dict(unit='multipath-mqvpn-auto-server-robot-a.service',
                      journal=tmp_path / 'a.json', override=tmp_path / 'a-override.json'),
        ROBOT_B: dict(unit='multipath-mqvpn-auto-server-robot-b.service',
                      journal=tmp_path / 'b.json', override=tmp_path / 'b-override.json')}
    base = dict(mptcp=dict(scheduler='default', congestion_control='cubic'),
                mpquic=dict(scheduler='wlb', congestion_control='bbr2'))
    selected = {ROBOT_A: json.loads(json.dumps(base)), ROBOT_B: json.loads(json.dumps(base))}
    choices = dict(mptcp=dict(status='FRESH', schedulers=['default'], congestion_controls=['cubic', 'reno']),
                   mpquic=dict(status='FRESH', schedulers=['wlb', 'minrtt'], congestion_controls=['bbr2']))

    def caps(writer=None):
        value = selected[writer]
        return dict(choices, selected=json.loads(json.dumps(value)), revision=pc.revision(value))
    restarted = []
    worker.capabilities = caps
    worker._install = lambda value, writer=None: selected.__setitem__(writer, json.loads(json.dumps(value)))
    worker._units = lambda protocols, writer=None: restarted.extend(
        worker.instances[writer]['unit'] if p == 'mpquic' else p for p in protocols)
    wanted = dict(base, mpquic=dict(scheduler='minrtt', congestion_control='bbr2'))
    result = worker.dispatch(ROBOT_B, 'apply', dict(nonce='0' * 64, protocols=wanted,
                                                     revision=pc.revision(base)))
    assert result['changed'] and restarted == ['multipath-mqvpn-auto-server-robot-b.service']
    assert selected[ROBOT_A] == base
    # The same MPTCP values pass; a different MPTCP value would change every robot.
    unchanged = worker.dispatch(ROBOT_A, 'apply', dict(nonce='0' * 64, protocols=base,
                                                        revision=pc.revision(base)))
    assert unchanged['changed'] is False
    other = dict(base, mptcp=dict(scheduler='default', congestion_control='reno'))
    with pytest.raises(PermissionError, match='shared by every robot'):
        worker.dispatch(ROBOT_A, 'apply', dict(nonce='0' * 64, protocols=other, revision=pc.revision(base)))


def test_control_pc_listens_once_for_every_robot(tmp_path):
    data = validate({
        'node': {'id': 'control', 'role': 'server'},
        'peers': [{'id': 'robot-a', 'application_address': '10.200.0.1'},
                  {'id': 'robot-b', 'application_address': '10.200.0.1'}],
        'omr': {'application_address': '10.249.0.1'}})
    router = json.loads(Path(generate(data, tmp_path)['files']['router.json5']).read_text())
    wan = [value for value in router['listen']['endpoints'] if not value.startswith('unixsock')]
    assert len(wan) == len(set(wan)) == 2
    assert all('10.249.0.1' in value for value in wan)
    subjects = {value['id'] for value in router['access_control']['subjects']}
    assert {'robot-a', 'robot-b'} <= subjects


def test_omr_addresses_need_no_parameter(tmp_path):
    """A fresh node.json5 from setup/pair has no application_address: both
    sides then use the addresses that `multipath omr` gives the OMR bridges."""
    control = validate({'node': {'id': 'control', 'role': 'server'},
                        'peers': [{'id': 'robot-a'}, {'id': 'robot-b'}]})
    robot = validate({'node': {'id': 'robot-a', 'role': 'router'}, 'peers': [{'id': 'control'}]})
    listen = json.loads(Path(generate(control, tmp_path/'c')['files']['router.json5']).read_text())
    connect = json.loads(Path(generate(robot, tmp_path/'r')['files']['router.json5']).read_text())
    wan = [v for v in listen['listen']['endpoints'] if not v.startswith('unixsock')]
    assert wan and all('/10.249.0.1:' in v for v in wan)
    assert connect['connect']['endpoints'] and all(
        '/10.249.0.1:' in v for v in connect['connect']['endpoints'])


def test_bootstrap_comes_from_node_file_addresses_on_local_networks():
    import ipaddress
    module = provision_module()
    peers = [{'id': 'robot-a', 'addresses': ['192.168.72.10', '169.254.3.4', 'fd00::1']},
             {'id': 'robot-b', 'addresses': ['192.168.72.11', '10.9.9.9']}]
    identities = {'robot-a': ROBOT_A, 'robot-b': ROBOT_B}
    networks = [('enx1', ipaddress.ip_network('192.168.72.0/24')),
                ('enx2', ipaddress.ip_network('169.254.0.0/16'))]
    rows = module.bootstrap_entries(peers, identities, networks)
    # Link-local, IPv6 and unreachable addresses are left to discovery.
    assert rows == [
        {'address': '192.168.72.10', 'port': 29991, 'peer_id': ROBOT_A, 'interface': 'enx1'},
        {'address': '192.168.72.11', 'port': 29991, 'peer_id': ROBOT_B, 'interface': 'enx1'}]


def test_robot_bundle_is_deterministic_and_complete(tmp_path, monkeypatch):
    import io
    import tarfile
    module = provision_module()
    robots, credentials, runtime = tmp_path / 'robots', tmp_path / 'credentials', tmp_path / 'rt'
    (robots / 'robot-a').mkdir(parents=True)
    for name in ('ca.crt', 'peer.crt', 'peer.key', 'identity.json'):
        (robots / 'robot-a' / name).write_text(name)
    credentials.mkdir()
    for name in ('ca.crt', 'mpquic.psk', 'shadowsocks-base.json'):
        (credentials / name).write_text(name)
    (runtime / 'mqvpn-runtime/lib').mkdir(parents=True)
    (runtime / 'mqvpn-runtime/launch').write_text('#!/bin/sh\n')
    (runtime / 'mqvpn-runtime/launch').chmod(0o755)
    (runtime / 'mqvpn-runtime/lib/libx.so').write_text('x')
    monkeypatch.setattr(module, 'ROBOTS', robots)
    monkeypatch.setattr(module, 'CREDENTIALS', credentials)
    monkeypatch.setattr(module, 'RUNTIME', runtime)
    first = module.bundle('robot-a', 'control', ROBOT_A, ROBOT_B)
    assert first == module.bundle('robot-a', 'control', ROBOT_A, ROBOT_B)
    with tarfile.open(fileobj=io.BytesIO(first)) as tar:
        names = {m.name: m for m in tar.getmembers()}
        meta = json.loads(tar.extractfile('bundle.json').read())
    assert meta == {'schema_version': 1, 'robot_id': 'robot-a', 'control_id': 'control',
                    'robot_peer_id': ROBOT_A, 'control_peer_id': ROBOT_B}
    assert {'pki/peer.key', 'credentials/mpquic.psk', 'mqvpn-runtime/launch',
            'mqvpn-runtime/lib/libx.so'} <= set(names)
    assert names['pki/peer.key'].mode == 0o600 and names['mqvpn-runtime/launch'].mode == 0o755


def test_pairing_code_carries_ssh_only_to_the_control_pc(tmp_path, monkeypatch):
    from multipath import onboarding
    monkeypatch.setattr(onboarding, 'interface_addresses',
                        lambda names: ['192.168.1.20'] if 'wlan0' in names else ['192.168.60.11'])
    monkeypatch.setattr(onboarding, 'repository_root', lambda: Path('/home/op/rmw_multipath_cpp'))
    monkeypatch.setenv('SUDO_USER', 'op')
    robot = tmp_path / 'robot.json5'
    robot.write_text(json.dumps({'schema_version': 3, 'node': {'id': 'robot-b', 'role': 'router'},
                                 'omr': {'interfaces': ['enx1'], 'management_interfaces': ['wlan0']}}))
    code = onboarding.pairing_code(robot)
    assert onboarding.decode_code(code)['ssh'] == {
        'user': 'op', 'host': '192.168.1.20', 'repository': '/home/op/rmw_multipath_cpp'}
    control = tmp_path / 'control.json5'
    control.write_text(json.dumps({'schema_version': 3, 'node': {'id': 'control', 'role': 'server'},
                                   'omr': {'interfaces': ['enx9'], 'management_interfaces': ['eno1']}}))
    onboarding.add_peer(code, control)
    peer = validate(json5.loads(control.read_text()))['peers'][0]
    assert peer['ssh']['host'] == '192.168.1.20'
    # A robot never stores how to log in to its control PC.
    control_code = onboarding.pairing_code(control)
    other = tmp_path / 'robot2.json5'
    other.write_text(json.dumps({'schema_version': 3, 'node': {'id': 'robot-c'},
                                 'omr': {'interfaces': ['enx1'], 'management_interfaces': ['wlan0']}}))
    onboarding.add_peer(control_code, other)
    assert 'ssh' not in validate(json5.loads(other.read_text()))['peers'][0]
    # Codes from earlier versions (without ssh) are still accepted.
    import base64
    old = {'id': 'robot-d', 'role': 'router', 'fixed': True, 'zenoh_id': 'ab', 'domain': 0, 'addresses': []}
    body = base64.urlsafe_b64encode(json.dumps(old).encode()).decode().rstrip('=')
    assert 'ssh' not in onboarding.decode_code('rmwmp1-' + body)


def test_each_robot_gets_its_own_mqvpn_port_subnet_and_tunnel():
    from multipath.config import peer_runtime
    data = validate({'node': {'id': 'control', 'role': 'server'},
                     'peers': [{'id': 'robot-a'}, {'id': 'robot-b'}, {'id': 'robot-c'}]})
    rows = [peer_runtime(data, p['id'], 'mpquic') for p in data['peers']]
    for key in ('udp_port', 'subnet', 'interface'):
        assert len({r[key] for r in rows}) == 3
    # The robot derives the same values from its own node file.
    robot = validate({'node': {'id': 'robot-b', 'role': 'router'}, 'peers': [{'id': 'control'}]})
    assert peer_runtime(robot, 'control', 'mpquic')['udp_port'] == rows[1]['udp_port']
    assert peer_runtime(robot, 'control', 'mpquic')['subnet'] == rows[1]['subnet']
