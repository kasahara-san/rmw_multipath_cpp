"""MPTCP endpoint ownership, partial apply recovery and foreign preservation."""
import json
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath import mptcp_paths


class Kernel:
    def __init__(self):
        self.endpoints = []
        self.fail = False

    def __call__(self, *argv):
        if argv == ('ip', '-j', 'mptcp', 'endpoint', 'show'):
            return json.dumps(self.endpoints)
        if argv[:4] == ('ip', 'mptcp', 'endpoint', 'delete'):
            self.endpoints = [r for r in self.endpoints if str(r['id']) != argv[-1]]
        elif argv[:4] == ('ip', 'mptcp', 'endpoint', 'add'):
            self.endpoints.append(dict(address=argv[4], dev=argv[6], id=int(argv[-1]),
                                       **{f: True for f in ('signal','subflow','fullmesh') if f in argv}))
            if self.fail:
                self.fail = False
                raise RuntimeError('crash after successful add')
        else:
            raise AssertionError(argv)
        return ''


def create(tmp_path, monkeypatch, kernel):
    monkeypatch.setattr(mptcp_paths, 'root_file', lambda p, *a: Path(p))
    return mptcp_paths.MPTCPPaths(dict(port=23456, id_start=128, id_end=135),
                                 tmp_path, 'client', kernel, lambda: 'namespace-a')


def candidate(address='169.254.30.1', dev='wan0', physical='a'):
    return dict(local_address=address, local_interface=dev, local_physical_id=physical)


def test_partial_kernel_add_recovers_without_adopting_foreign(tmp_path, monkeypatch):
    k = Kernel(); m = create(tmp_path, monkeypatch, k)
    k.fail = True
    with pytest.raises(RuntimeError):
        m.reconcile([candidate()])
    m = create(tmp_path, monkeypatch, k)
    m.reconcile([candidate()])
    assert len(k.endpoints) == 1
    m.reconcile([])
    assert not k.endpoints


def test_renumber_updates_only_owned_endpoint(tmp_path, monkeypatch):
    k = Kernel(); m = create(tmp_path, monkeypatch, k)
    foreign = dict(id=1, address='192.0.2.1', dev='admin0', signal=True)
    k.endpoints.append(foreign)
    m.reconcile([candidate()]); m.reconcile([candidate('169.254.30.2')])
    assert foreign in k.endpoints
    assert next(r for r in k.endpoints if r['id'] == 128)['address'] == '169.254.30.2'
    m.reconcile([])
    assert k.endpoints == [foreign]


def test_changed_kernel_owner_is_never_deleted(tmp_path, monkeypatch):
    k = Kernel(); m = create(tmp_path, monkeypatch, k)
    m.reconcile([candidate()])
    k.endpoints[0]['dev'] = 'foreign0'
    with pytest.raises(PermissionError):
        m.reconcile([])
    assert k.endpoints[0]['dev'] == 'foreign0'


def test_reboot_does_not_adopt_reused_ids(tmp_path, monkeypatch):
    k = Kernel(); m = create(tmp_path, monkeypatch, k)
    m.reconcile([candidate()])
    m.namespace = lambda: 'namespace-b'
    with pytest.raises(PermissionError):
        m.reconcile([candidate()])
    assert len(k.endpoints) == 1


def test_implicit_kernel_renumber_is_recovered_by_owned_address(tmp_path, monkeypatch):
    k = Kernel(); m = create(tmp_path, monkeypatch, k)
    m.reconcile([candidate()])
    k.endpoints[0] = dict(id=131, address='169.254.30.1', implicit=True)
    m.reconcile([candidate()])
    assert k.endpoints == [dict(id=131, address='169.254.30.1', implicit=True)]


def test_nsenter_ifindex_alias_is_accepted_for_owned_server_endpoint(tmp_path, monkeypatch):
    k = Kernel()
    monkeypatch.setattr(mptcp_paths, 'root_file', lambda p, *a: Path(p))
    m = mptcp_paths.MPTCPPaths(dict(port=23456, id_start=128, id_end=135),
        tmp_path, 'server', k, lambda: 'namespace-a')
    m.reconcile([candidate()])
    k.endpoints[0]['dev'] = 'if974'
    m.reconcile([candidate()])
    assert len(k.endpoints) == 1
