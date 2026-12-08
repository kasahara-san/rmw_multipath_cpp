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
