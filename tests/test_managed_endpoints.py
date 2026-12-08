import importlib.util
import json
import os
from pathlib import Path
import time

MODULE = Path(__file__).resolve().parents[1]/'control/multipath/managed_endpoints.py'
spec = importlib.util.spec_from_file_location('managed_endpoints', MODULE)
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)


def test_namespace_inventory_is_bound_to_parent_and_fresh(tmp_path, monkeypatch):
    now = time.time()
    path = tmp_path/'status.json'
    data = dict(acquired_at=now, ttl_seconds=8, links=[dict(interface='eth9', carrier=True,
        parent_ifindex=7, parent_mac='02:00:00:00:00:01', guest_interface='mpabc',
        guest_addresses=['169.254.20.30'])])
    path.write_text(json.dumps(data)); path.chmod(0o644)
    original = Path.stat
    def root_stat(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        return os.stat_result(tuple(value)[:4]+(0,)+tuple(value)[5:]) if self == path else value
    monkeypatch.setattr(Path, 'stat', root_stat)
    interfaces = [dict(interface='eth9', ifindex=7, mac='02:00:00:00:00:01', physical_id='physical-a')]
    endpoints = module.advertised(interfaces, [(path, 'omr_server_namespace')])
    assert len(endpoints) == 1 and endpoints[0]['physical_id'] == 'physical-a'
    assert len(module.remote_candidates(dict(managed_endpoints=endpoints), 'physical-a', now)) == 1
    assert not module.remote_candidates(dict(managed_endpoints=endpoints), 'physical-b', now)
    assert endpoints[0]['expires_at'] >= now+29
    assert not module.remote_candidates(dict(managed_endpoints=endpoints), 'physical-a', now+31)
    interfaces[0]['ifindex'] = 8  # A new USB instance cannot inherit the old observation.
    assert not module.advertised(interfaces, [(path, 'omr_server_namespace')])
    data['acquired_at'] = now-20; path.write_text(json.dumps(data))
    assert not module.advertised(interfaces, [(path, 'omr_server_namespace')])


def test_untrusted_transport_fields_never_become_commands():
    now = time.time()
    base = dict(provider='omr_server_namespace', address='169.254.2.3', interface='mpabc',
        parent_interface='eth0', physical_id='a', acquired_at=now, expires_at=now+8)
    for change in (dict(interface='eth0;id'), dict(address='127.0.0.1'),
                   dict(expires_at=now+3600), dict(provider='shell'), dict(acquired_at=now+1)):
        assert not module.remote_candidates(dict(managed_endpoints=[dict(base, **change)]), 'a', now)


def test_root_enrolled_public_endpoint_is_certificate_manifest_candidate():
    now = time.time()
    interfaces = [dict(interface='wan0', ifindex=7, mac='02:00:00:00:00:01',
                       physical_id='physical-public')]
    endpoints = module.advertised(interfaces, [],
        [dict(interface='wan0', address='8.8.8.8')])
    assert len(endpoints) == 1
    assert endpoints[0]['provider'] == 'omr_routed_server'
    assert module.remote_candidates(dict(managed_endpoints=endpoints),
                                    'physical-public', time.time())
    assert not module.advertised(interfaces, [],
        [dict(interface='wan0', address='192.168.1.2')])
