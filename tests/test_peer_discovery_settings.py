import pytest

from multipath import peer_discovery as module


def settings(interface='eth0'):
    peer = '11111111-1111-4111-8111-111111111111'
    return {
        'ca_file': '/tmp/ca',
        'certificate_file': '/tmp/cert',
        'private_key_file': '/tmp/key',
        'approved_peer_ids': [peer],
        'bootstrap': [{'address': '192.0.2.10', 'peer_id': peer,
                       'interface': interface}],
    }


def test_bootstrap_can_be_bound_to_an_enrolled_interface():
    module.validate_settings(settings())


@pytest.mark.parametrize('value', ['eth0;id', '', 'x' * 16])
def test_bootstrap_rejects_invalid_interface(value):
    with pytest.raises(ValueError):
        module.validate_settings(settings(value))


def test_path_probe_is_marked_network_control(monkeypatch):
    # A probe at DSCP 0 queues behind application classes on a saturated
    # path, times out and lets the lease of a busy path expire.
    calls = []

    class Fake:
        def __init__(self, *args): pass
        def settimeout(self, value): pass
        def setsockopt(self, level, name, value): calls.append((level, name, value))
        def bind(self, address): calls.append('bind')
        def connect(self, address): raise ConnectionRefusedError
        def close(self): pass

    monkeypatch.setattr(module.socket, 'socket', Fake)
    discovery = module.Discovery.__new__(module.Discovery)
    discovery.settings = {}
    with pytest.raises(OSError):
        discovery.probe({'interface': 'eth0', 'address': '192.0.2.1'}, '192.0.2.10', 29991)
    tos = (module.socket.IPPROTO_IP, module.socket.IP_TOS, 48 << 2)
    assert tos in calls and calls.index(tos) < calls.index('bind')
