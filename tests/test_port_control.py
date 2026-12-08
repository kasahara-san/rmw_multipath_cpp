"""Real bind/socket ownership checks plus lease failure cases; no VPN claims."""
import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath.port_control import ServerPorts
from multipath import port_control


@pytest.fixture
def ports(tmp_path):
    # A loopback fixture exercises the real kernel without claiming an enrolled
    # physical endpoint. Production enrollment rejects a loopback bind address.
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); start = s.getsockname()[1]
    worker = ServerPorts.__new__(ServerPorts)
    worker.settings = dict(ports=list(range(start,start+32)), bind_address='127.0.0.1',
        ros_uid=os.getuid(), router_executable=sys.executable)
    worker.lock = threading.RLock(); worker.path = tmp_path/'leases.json'
    worker.leases = {}; worker.boot = 'boot-a'
    return worker


def row(ports, reliability='reliable'):
    return dict(id='test', port=ports.settings['ports'][0], mode='mpquic', reliability=reliability)


def operation(worker, owner, name):
    return worker.dispatch('cert-a', name, dict(nonce='0'*64, owner=owner))


def listener(port):
    child = subprocess.Popen([sys.executable, '-u', '-c', '''import socket,sys,time
sockets=[]
for kind in (socket.SOCK_STREAM,socket.SOCK_DGRAM):
 s=socket.socket(socket.AF_INET,kind);s.bind(('127.0.0.1',int(sys.argv[1])))
 if kind==socket.SOCK_STREAM:s.listen()
 sockets.append(s)
print('ready',flush=True);time.sleep(30)
''', str(port)], stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == 'ready'
    return child


def test_real_os_conflict_selects_another_port_and_fixed_mode_rejects(ports):
    with socket.socket() as busy:
        busy.bind(('127.0.0.1', row(ports)['port'])); busy.listen()
        with pytest.raises(ValueError, match='no conflict-free port'):
            ports.reserve(str(uuid.uuid4()), 'cert-a', [row(ports)], automatic=False)
        lease = ports.reserve(str(uuid.uuid4()), 'cert-a', [row(ports)])
        assert lease['bindings'][0]['port'] != row(ports)['port']


def test_pending_reservation_opens_nothing_and_blocks_other_owners(ports):
    owner = str(uuid.uuid4())
    first = ports.reserve(owner, 'cert-a', [row(ports)])
    assert not ports.active_ports()
    assert operation(ports, owner, 'ports-commit')['state'] == 'WAITING_FOR_LISTENERS'
    second = ports.reserve(str(uuid.uuid4()), 'cert-a', [row(ports)])
    assert first['bindings'][0]['port'] != second['bindings'][0]['port']


def test_restart_reuses_verified_negotiated_port_before_free_default(ports):
    owner = str(uuid.uuid4())
    proposed = row(ports)
    negotiated = ports.settings['ports'][1]
    child = listener(negotiated)
    try:
        ports.leases[owner] = dict(writer='cert-a', boot_id=ports.boot,
            expired=False, expires_at=time.time()+60,
            active=[dict(proposed, port=negotiated)])
        lease = ports.reserve(owner, 'cert-a', [proposed])
        assert lease['bindings'][0]['port'] == negotiated
    finally:
        child.terminate(); child.wait(timeout=3)


def test_actual_listener_uid_and_elf_are_required_for_commit_and_renew(ports):
    owner = str(uuid.uuid4()); lease = ports.reserve(owner, 'cert-a', [row(ports,'best_effort')])
    port = lease['bindings'][0]['port']; child = listener(port)
    try:
        result = operation(ports, owner, 'ports-commit')
        assert result['state'] == 'ACTIVE'
        assert {r['listener_pid'] for r in result['observations']} == {child.pid}
        assert ports.active_ports() == [port]
        assert operation(ports, owner, 'ports-commit')['state'] == 'ACTIVE'
        ports.settings['router_executable'] = '/usr/bin/sleep'
        assert not ports.active_ports()
        assert operation(ports, owner, 'ports-renew')['state'] == 'WAITING_FOR_LISTENERS'
    finally:
        child.terminate(); child.wait(timeout=3)


def test_root_enrolled_copy_accepts_same_elf_at_another_path(ports,tmp_path,monkeypatch):
    enrolled = tmp_path/'enrolled-python'
    enrolled.write_bytes(Path(sys.executable).read_bytes())
    enrolled.chmod(0o755)
    monkeypatch.setattr(port_control,'root_file',lambda p,*args:Path(p).resolve())
    ports.settings['router_executable'] = str(enrolled)
    child = listener(ports.settings['ports'][0])
    try:
        inventory = ports.listener_inventory()
        assert inventory[('tcp',ports.settings['ports'][0])] == child.pid
        assert inventory[('udp',ports.settings['ports'][0])] == child.pid
    finally:
        child.terminate(); child.wait(timeout=3)


def test_expired_lease_is_only_a_hint_until_fresh_authentication_and_socket_proof(ports):
    owner = str(uuid.uuid4()); lease = ports.reserve(owner, 'cert-a', [row(ports)])
    port = lease['bindings'][0]['port']; child = listener(port)
    try:
        assert operation(ports, owner, 'ports-commit')['state'] == 'ACTIVE'
        ports.boot = 'boot-b'; ports.expire()
        assert not ports.active_ports()
        with pytest.raises(ValueError, match='expired'):
            operation(ports, owner, 'ports-renew')
        lease = ports.reserve(owner, 'cert-a', [dict(row(ports),port=port)])
        assert lease['bindings'][0]['port'] == port
        assert operation(ports, owner, 'ports-commit')['state'] == 'ACTIVE'
    finally:
        child.terminate(); child.wait(timeout=3)
    assert not ports.active_ports()


def test_certificate_and_pool_boundaries_are_independent_of_claimed_owner(ports):
    owner = str(uuid.uuid4()); ports.reserve(owner, 'cert-a', [row(ports)])
    with pytest.raises(PermissionError):
        ports.reserve(owner, 'cert-b', [row(ports)])
    with pytest.raises(PermissionError):
        ports.dispatch('cert-b', 'ports-release', dict(nonce='0'*64,owner=owner))
    with pytest.raises(ValueError, match='exceeds'):
        ports.reserve(str(uuid.uuid4()),'cert-a',[row(ports)],allowed_ports=[443])
    assert operation(ports, owner, 'ports-release')['state'] == 'RELEASED'
    assert operation(ports, owner, 'ports-release')['state'] == 'RELEASED'


def test_best_effort_waits_for_both_graph_tcp_and_payload_udp(ports):
    owner = str(uuid.uuid4()); lease = ports.reserve(owner,'cert-a',[row(ports,'best_effort')])
    port = lease['bindings'][0]['port']
    with socket.socket() as tcp:
        tcp.bind(('127.0.0.1',port)); tcp.listen()
        result = operation(ports,owner,'ports-commit')
        assert result['state'] == 'WAITING_FOR_LISTENERS'
        assert not ports.active_ports()


def test_rejected_request_keeps_existing_leases_unchanged(ports):
    owner = str(uuid.uuid4()); ports.reserve(owner,'cert-a',[row(ports)])
    before = copy.deepcopy(ports.leases)
    for request in [[], [row(ports),row(ports)], [dict(row(ports),mode='mptcp',reliability='best_effort')]]:
        with pytest.raises(ValueError): ports.reserve(owner,'cert-a',request)
    assert ports.leases == before


def test_listener_proof_waits_for_fresh_matching_forward_and_output_kernel_state(ports,tmp_path,monkeypatch):
    owner=str(uuid.uuid4());lease=ports.reserve(owner,'cert-a',[row(ports,'best_effort')])
    port=lease['bindings'][0]['port'];child=listener(port)
    state=tmp_path/'status.json'
    ports.worker=SimpleNamespace(profile=dict(runtime_status=str(state)),l2=SimpleNamespace(leader=lambda:(123,456)))
    monkeypatch.setattr(port_control,'root_file',lambda p,*args:Path(p).resolve())
    try:
        operation(ports,owner,'ports-commit')
        now=time.time()
        forward={'nftables':[{'rule':{'expr':[{'match':{'left':{'payload':dict(protocol=p,field='dport')},'right':port}}]}} for p in ('tcp','udp')]}
        output={'nftables':[{'set':dict(name='admitted_'+p,elem=[{'elem':dict(val=port,expires=9)}])} for p in ('tcp','udp')]}
        value=dict(acquired_at=now,ttl_seconds=8,application_forwarding_kernel=dict(value=forward,
            observed_at=now,ttl_seconds=8,namespace_inode=456,
            output=dict(value=output,observed_at=now,ttl_seconds=8,namespace_inode=456)))
        state.write_text(json.dumps(value))
        assert operation(ports,owner,'ports-status')['state']=='KERNEL_APPLIED'
        missing=copy.deepcopy(value);missing['application_forwarding_kernel']['output']['value']['nftables'][1]['set']['elem']=[]
        state.write_text(json.dumps(missing))
        assert operation(ports,owner,'ports-status')['state']=='WAITING_FOR_KERNEL'
        stale=copy.deepcopy(value);stale['application_forwarding_kernel']['observed_at']=now-30
        state.write_text(json.dumps(stale))
        assert operation(ports,owner,'ports-status')['state']=='WAITING_FOR_KERNEL'
        wrong=copy.deepcopy(value);wrong['application_forwarding_kernel']['namespace_inode']=789
        state.write_text(json.dumps(wrong))
        assert operation(ports,owner,'ports-status')['state']=='WAITING_FOR_KERNEL'
    finally:
        child.terminate();child.wait(timeout=3)
