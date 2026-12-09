"""Failure injection for two-sided protocol configuration and stale revisions."""
import copy
import json
from pathlib import Path
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath import protocol_control as pc

BASE = dict(mptcp=dict(scheduler='default', congestion_control='cubic'),
            mpquic=dict(scheduler='minrtt', congestion_control='bbr2'))
WANTED = dict(mptcp=dict(scheduler='default', congestion_control='reno'),
              mpquic=dict(scheduler='wlb', congestion_control='cubic'))


def caps(selected):
    return dict(selected=copy.deepcopy(selected), revision=pc.revision(selected),
        mptcp=dict(schedulers=['default'], congestion_controls=['cubic', 'reno']),
        mpquic=dict(schedulers=['minrtt', 'wlb'], congestion_controls=['bbr2', 'cubic']),
        restart_scope='transport only')


@pytest.mark.parametrize('value', [dict(tcp={}), dict(mpquic=dict(scheduler='$(id)')),
    dict(mpquic=dict(binary='/tmp/override')), dict(mptcp=dict(scheduler='minrtt'))])
def test_unavailable_or_non_selector_requests_are_rejected(value):
    with pytest.raises(ValueError):
        wanted = copy.deepcopy(BASE)
        for protocol, settings in pc.selection(value).items():
            wanted[protocol].update(settings)
        pc.validate_choices(wanted, caps(BASE))


def client(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, 'root_file', lambda path, *a: Path(path))
    worker = pc.ClientProtocols.__new__(pc.ClientProtocols)
    worker.state = tmp_path; worker.journal = tmp_path/'protocol-transaction.json'
    worker.recovering = False; worker.cache = None
    values = dict(local=copy.deepcopy(BASE), remote=copy.deepcopy(BASE))
    calls = []; failure = {'remaining': 0}
    def call(side, operation, request=None):
        calls.append((side, operation))
        if operation == 'apply':
            values[side] = copy.deepcopy(request['protocols'] if side == 'remote' else request)
            if side == 'local' and failure['remaining']:
                failure['remaining'] -= 1
                raise RuntimeError('injected crash after local mutation')
        result = caps(values[side]); result['ok'] = True
        return result
    worker.local = lambda op, val=None, expected=None: call('local', op, val)
    worker.remote = lambda op, val=None: call('remote', op, val)
    return worker, values, calls, failure


def test_protocol_failure_restores_both_realized_selections(tmp_path, monkeypatch):
    worker, values, _, failure = client(tmp_path, monkeypatch)
    failure['remaining'] = 1
    with pytest.raises(RuntimeError, match='ROLLED_BACK'):
        worker.apply(WANTED)
    assert values == dict(local=BASE, remote=BASE)
    assert json.loads(worker.journal.read_text())['status'] == 'ROLLED_BACK'


def test_interrupted_transaction_is_restored_before_new_capabilities(tmp_path, monkeypatch):
    worker, values, _, _ = client(tmp_path, monkeypatch)
    values['remote'] = copy.deepcopy(WANTED)
    worker.journal.write_text(json.dumps(dict(status='APPLYING', before=dict(local=BASE, remote=BASE))))
    worker.capabilities()
    assert values == dict(local=BASE, remote=BASE)
    assert json.loads(worker.journal.read_text())['status'] == 'RECOVERED_AFTER_INTERRUPTION'


def test_identical_apply_does_not_restart_either_transport(tmp_path, monkeypatch):
    worker, _, calls, _ = client(tmp_path, monkeypatch)
    assert worker.apply(BASE)['changed'] is False
    assert all(operation == 'capabilities' for _, operation in calls)


def test_rollback_does_not_overwrite_another_committed_selection(tmp_path, monkeypatch):
    worker, values, _, _ = client(tmp_path, monkeypatch)
    foreign = copy.deepcopy(BASE); foreign['mpquic']['scheduler'] = 'wlb'
    values['remote'] = foreign
    with pytest.raises(RuntimeError, match='rollback failed: remote'):
        worker.restore(dict(local=BASE, remote=BASE), expected=WANTED)
    assert values['remote'] == foreign


def test_server_authorization_revision_and_restart_failure(tmp_path, monkeypatch):
    worker = pc.ServerProtocols.__new__(pc.ServerProtocols)
    worker.settings = dict(writers=['approved-writer']); worker.lock = threading.RLock()
    worker.journal = tmp_path/'server-transaction.json'; worker.error = None
    worker.instances = {'approved-writer': dict(journal=worker.journal)}
    selected = copy.deepcopy(BASE); restarted = []
    worker.capabilities = lambda writer=None: caps(selected)
    worker._install = lambda value, writer=None: (selected.clear(), selected.update(copy.deepcopy(value)))
    def units(protocols, writer=None):
        restarted.extend(protocols)
        if selected == WANTED:
            raise RuntimeError('transport restart failed')
    worker._units = units
    request = dict(nonce='0'*64, protocols=WANTED, revision='old-revision')
    with pytest.raises(PermissionError):
        worker.dispatch('other-peer', 'apply', request)
    with pytest.raises(ValueError, match='revision'):
        worker.dispatch('approved-writer', 'apply', request)
    assert selected == BASE and not restarted
    request['revision'] = pc.revision(BASE)
    with pytest.raises(RuntimeError, match='ROLLED_BACK'):
        worker.dispatch('approved-writer', 'apply', request)
    assert selected == BASE
    assert json.loads(worker.journal.read_text())['status'] == 'ROLLED_BACK'


def test_capability_matrix_contains_only_both_endpoints_choices(tmp_path, monkeypatch):
    worker, _, _, _ = client(tmp_path, monkeypatch)
    original = worker.remote
    def remote(op, val=None):
        result = original(op, val)
        result['mpquic']['schedulers'] = ['minrtt']
        return result
    worker.remote = remote
    assert worker.capabilities()['mpquic']['schedulers'] == ['minrtt']
    with pytest.raises(ValueError, match='unavailable mpquic scheduler'):
        worker.validate(dict(mpquic=dict(scheduler='wlb')))


def test_effective_server_config_enables_bounded_datagram_reorder(tmp_path, monkeypatch):
    base = tmp_path/'server.conf'
    override = tmp_path/'override.json'
    output = tmp_path/'effective.conf'
    base.write_text('[Multipath]\nScheduler = minrtt\nCC = bbr2\n')
    override.write_text(json.dumps(dict(mpquic=dict(
        scheduler='wlb', congestion_control='bbr2'))))
    monkeypatch.setattr(pc, 'root_file', lambda path, *a: Path(path))
    assert pc.effective_mqvpn(base, override, output) == str(output)
    text = output.read_text()
    assert '[Reorder]\nEnabled = true\nMaxWaitMs = 500\nCapPackets = 8192\n' in text
    assert text.endswith('CapPackets = 8192\n')
    assert output.stat().st_mode & 0o777 == 0o600


def test_router_follows_the_mptcp_setting_shared_by_every_robot(tmp_path, monkeypatch):
    worker, values, calls, _ = client(tmp_path, monkeypatch)
    # A fresh OMR image starts on its own MPTCP congestion control.
    values['local']['mptcp']['congestion_control'] = 'reno'
    original = worker.remote
    def remote(op, val=None):
        result = original(op, val)
        result['mptcp']['shared_by_all_robots'] = True
        return result
    worker.remote = remote
    mpquic = dict(mpquic=dict(scheduler='wlb'))
    assert worker.apply(mpquic)['changed'] is True
    assert values['local']['mptcp'] == BASE['mptcp'] == values['remote']['mptcp']
    assert values['local']['mpquic']['scheduler'] == values['remote']['mpquic']['scheduler'] == 'wlb'
    with pytest.raises(ValueError, match='shared by every robot'):
        worker.validate(dict(mptcp=dict(congestion_control='reno')))
