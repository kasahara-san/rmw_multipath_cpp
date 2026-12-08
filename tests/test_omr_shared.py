"""Failure injection at the privileged shared-overlay ownership boundary."""
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath import omr_shared


class Kernel:
    def __init__(self):
        self.rules = []
        self.routes = []
        self.fail = False

    def query(self, *args, **kwargs):
        assert args[0][:7] == ['ip', '-N', '-j', '-4', 'route', 'show', 'table']
        return SimpleNamespace(returncode=0, stdout=json.dumps(self.routes))

    def command(self, *argv):
        if argv == ('ip', '-j', '-4', 'rule'):
            return json.dumps(self.rules)
        if argv[2:4] == ('rule', 'add'):
            self.rules.append(dict(priority=14500, dst='10.44.1.1', table=24500, src='all'))
        elif argv[2:4] == ('rule', 'del'):
            self.rules = []
        elif argv[2:4] == ('route', 'flush'):
            self.routes = []
        elif argv[2:4] == ('route', 'replace'):
            if 'unreachable' in argv:
                row = dict(dst='default', type='7', metric=32760, protocol='187')
            else:
                row = dict(dst='default', dev='uplink0', gateway='10.44.0.2', protocol=187)
            self.routes = [r for r in self.routes if r.get('type') != row.get('type')]+[row]
            if self.fail:
                self.fail = False
                raise RuntimeError('crash after kernel mutation')
        else:
            raise AssertionError(argv)
        return ''


def worker(tmp_path, monkeypatch, kernel):
    obj = omr_shared.OMRShared.__new__(omr_shared.OMRShared)
    obj.config = dict(destination='10.44.1.1', local_address='10.44.0.1',
        uplink_interface='uplink0', gateway='10.44.0.2', route_table=24500,
        rule_priority=14500, ports=[28401, 28402])
    obj.state = tmp_path
    obj._command = kernel.command
    monkeypatch.setattr(omr_shared.subprocess, 'run', kernel.query)
    monkeypatch.setattr(omr_shared, 'root_file', lambda p, *args: Path(p))
    return obj


def test_route_journal_recovers_partial_apply_and_releases(tmp_path, monkeypatch):
    kernel = Kernel()
    obj = worker(tmp_path, monkeypatch, kernel)
    kernel.fail = True
    with pytest.raises(RuntimeError, match='crash'):
        obj.host_routing()
    restarted = worker(tmp_path, monkeypatch, kernel)
    restarted.host_routing()
    assert len(kernel.rules) == 1
    assert len(kernel.routes) == 2
    restarted.host_routing()
    assert len(kernel.rules) == 1
    restarted.host_routing(release=True)
    restarted.host_routing(release=True)
    assert not kernel.routes and not kernel.rules


@pytest.mark.parametrize('foreign', ['unrecorded_route', 'foreign_rule', 'foreign_route'])
def test_foreign_resources_are_never_adopted(tmp_path, monkeypatch, foreign):
    kernel = Kernel()
    obj = worker(tmp_path, monkeypatch, kernel)
    if foreign != 'unrecorded_route':
        obj.host_routing()
    if foreign == 'foreign_rule':
        kernel.rules[0]['fwmark'] = '0x12'
    else:
        kernel.routes.append(dict(dst='default', protocol=187, dev='foreign0', gateway='10.44.0.2'))
    before = json.dumps([kernel.rules, kernel.routes])
    with pytest.raises(PermissionError):
        obj.host_routing()
    assert json.dumps([kernel.rules, kernel.routes]) == before


def test_shared_plan_preserves_reliability_and_rejects_unsupported_settings(tmp_path, monkeypatch):
    obj = worker(tmp_path, monkeypatch, Kernel())
    request = dict(mode='mpquic', network={}, classes={
        'control': dict(priority=1, dscp=46, port=28401, reliability='reliable'),
        'image': dict(priority=1, dscp=46, port=28402, reliability='best_effort')})
    rows = obj.plan(request)
    assert [r['reliability'] for r in rows] == ['reliable', 'best_effort']
    assert all(r['resource']['shared'] for r in rows)
    request['network']['protocols'] = dict(mpquic=dict(scheduler='invented'))
    with pytest.raises(ValueError, match='protocol'):
        obj.plan(request)
    request['network'] = {}
    request['classes']['control']['mode'] = 'mptcp'
    with pytest.raises(ValueError, match='MPQUIC only'):
        obj.plan(request)


def test_missing_kernel_table_does_not_parse_truncated_json(tmp_path, monkeypatch):
    kernel = Kernel()
    obj = worker(tmp_path, monkeypatch, kernel)
    monkeypatch.setattr(omr_shared.subprocess, 'run', lambda *a, **kw:
                        SimpleNamespace(returncode=2, stdout='['))
    obj.host_routing()
    assert kernel.rules and kernel.routes


def test_mixed_modes_keep_equal_priority_and_reliability_separate(tmp_path, monkeypatch):
    obj = worker(tmp_path, monkeypatch, Kernel())
    obj.config['mptcp'] = True
    request = dict(mode='mpquic', network={}, classes={
        'one': dict(priority=1, dscp=46, port=28401, reliability='reliable', mode='mptcp'),
        'two': dict(priority=1, dscp=46, port=28402, reliability='reliable', mode='mpquic')})
    rows = obj.plan(request)
    assert [(r['mode'], r['port']) for r in rows] == [('mptcp', 28401), ('mpquic', 28402)]
    calls = []
    obj._flows = lambda rows: calls.append(('flows', rows)) or dict(ok=True)
    obj._routing = lambda ports: calls.append(('ports', ports)) or dict(ok=True)
    result = obj._apply_rows(rows)
    assert calls[1] == ('ports', [28402])
    assert result['uses_mpquic']
    request['classes']['one']['reliability'] = 'best_effort'
    with pytest.raises(ValueError, match='true Best Effort'):
        obj.plan(request)


def test_reliability_change_is_a_backend_change():
    from multipath.backend import Backend
    reliable = dict(mode='mpquic', network={}, classes=dict(a=dict(
        priority=1, reliability='reliable', port=28000, dscp=46)))
    import copy
    best_effort = copy.deepcopy(reliable)
    best_effort['classes']['a']['reliability'] = 'best_effort'
    assert Backend.projection(reliable) != Backend.projection(best_effort)


def test_omr_client_enables_the_matching_datagram_reorder_window():
    script = (Path(__file__).resolve().parents[1]/'bringup/omr-multipath-mqvpn').read_text()
    for setting in ("echo '[Reorder]'", "echo 'Enabled = true'",
                    "echo 'MaxWaitMs = 500'", "echo 'CapPackets = 8192'"):
        assert setting in script


def test_omr_client_translates_control_socket_to_native_loopback_listen():
    script = (Path(__file__).resolve().parents[1]/'bringup/omr-multipath-mqvpn').read_text()
    assert 'config_get control_port control control_port' in script
    assert '[ "$control_addr" = 127.0.0.1 ]' in script
    assert 'awk -v listen="$control_listen"' in script
    assert 'print "Listen = " listen' in script


def tick_worker():
    obj = omr_shared.OMRShared.__new__(omr_shared.OMRShared)
    obj.request = dict(mode='mpquic', network={}, classes={
        'data': dict(priority=2, dscp=16, port=28401,
                     reliability='best_effort')})
    obj.next_tick = 0
    obj.config = {'port_management': False, 'mptcp': False, 'ports': [28401],
                  'local_address': '10.44.0.1', 'destination': '10.44.1.1'}
    obj.applied = dict(tunnel_address_present=True, uses_mpquic=True)
    obj.applied_signature = obj._rows_signature(obj.plan(obj.request, check_protocols=False))
    obj.last_error = None
    return obj


def test_stable_tick_reconciles_owned_route_without_reapplying_mptcp_flows():
    obj = tick_worker()
    calls = []
    obj.host_routing = lambda: calls.append('host-route')
    obj._routing = lambda ports: calls.append(('routing', ports)) or dict(
        tunnel_address_present=True)
    obj._apply_rows = lambda rows: (_ for _ in ()).throw(AssertionError('data plane reapplied'))
    obj.tick()
    assert calls == ['host-route', ('routing', [28401])]
    assert obj.last_error is None


def test_tick_retries_a_missing_mpquic_tunnel_once_available():
    obj = tick_worker()
    obj.applied['tunnel_address_present'] = False
    calls = []
    obj.host_routing = lambda: calls.append('route')
    obj._apply_rows = lambda rows: calls.append(('apply', rows)) or dict(
        tunnel_address_present=True, uses_mpquic=True)
    obj.tick()
    assert calls[0] == 'route'
    assert calls[1][0] == 'apply'
    assert obj.applied['tunnel_address_present'] is True


def test_server_role_never_calls_openwrt_router_helpers(tmp_path):
    obj = omr_shared.OMRShared.__new__(omr_shared.OMRShared)
    obj.role = 'server'
    obj.config = dict(destination='10.44.1.1', local_address='10.44.0.1',
        uplink_interface='server0', gateway='10.44.0.2', route_table=24500,
        rule_priority=14500, ports=[28401, 28402], mptcp=True)
    obj.state = tmp_path
    obj.l2 = None
    obj.host_routing()
    request = dict(mode='mpquic', network={'protocols': {
        'mptcp': {'scheduler': 'default', 'congestion_control': 'bbr'},
        'mpquic': {'scheduler': 'minrtt', 'congestion_control': 'bbr'},
    }}, classes={
        'commands': dict(priority=1, dscp=46, port=28401,
                         reliability='reliable', mode='mptcp'),
        'state': dict(priority=3, dscp=18, port=28402,
                      reliability='best_effort', mode='mpquic')})
    rows = obj.plan(request)
    assert {row['role'] for row in rows} == {'server'}
    result = obj._apply_rows(rows)
    assert result['mptcp']['state'] == 'SERVER_LISTENER_ENROLLED'
    assert result['state'] == 'SERVER_FORWARDING_ENROLLED'
    assert result['uses_mpquic'] is True

    obj.host_routing = lambda: None
    obj.status = lambda: {'state': 'APPLICATION_LISTENERS_APPLIED'}
    obj.applied = None
    obj.applied_signature = None
    obj.request = None
    obj.last_error = None
    applied = obj.apply(request)
    assert applied['protocol_changes'] == {
        'changed': False, 'state': 'COORDINATED_BY_OMR_ROUTER'}
    assert applied['backend_restarted'] is False
    assert obj.snapshot_runtime(request) is None


def test_server_status_uses_fresh_native_shared_mpquic_connection(tmp_path, monkeypatch):
    now = omr_shared.time.time()
    peer = tmp_path / 'peer.json'
    peer.write_text(json.dumps({
        'acquired_at': now, 'ttl_seconds': 10,
        'selected_paths': [{'expires_at': now + 5}],
        'peer_management_paths': [],
        'shared_mqvpn': {
            'status': 'FRESH', 'expires_at': now + 5,
            'value': {'get_status': {'ok': True, 'n_clients': 1, 'clients': [{
                'paths': [{'state_label': 'active'}, {'state_label': 'active'}]
            }]}}
        }
    }))
    monkeypatch.setattr(omr_shared, 'root_file', lambda p, *args: Path(p))
    obj = omr_shared.OMRShared.__new__(omr_shared.OMRShared)
    obj.role = 'server'
    obj.config = {'peer_status': str(peer), 'port_management': False}
    obj.state = tmp_path
    obj.request = {'classes': {}}
    obj.last_error = None
    obj.applied = {'uses_mpquic': True, 'tunnel_address_present': False}
    result = obj.status()
    assert result['state'] == 'APPLICATION_ROUTES_APPLIED'
    assert result['native_mpquic'] == {
        'status': 'FRESH', 'connected': True, 'clients': 1, 'active_paths': 2}
