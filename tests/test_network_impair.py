import importlib.util
import pathlib


PATH = pathlib.Path(__file__).parents[1]/'bringup/network-impair.py'
SPEC = importlib.util.spec_from_file_location('network_impair', PATH)
MODULE = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(MODULE)


def inventory():
    return {'paths': [
        {'state':'AUTHENTICATED_BIDIRECTIONAL','expires_at':10**20,
         'local':{'interface':'radio_a','address':'192.168.50.20','physical_id':'a'},
         'remote_address':'192.168.50.10'},
        {'state':'AUTHENTICATED_BIDIRECTIONAL','expires_at':10**20,
         'local':{'interface':'radio_b','address':'192.168.51.20','physical_id':'b'},
         'remote_address':'192.168.51.10'},
        {'state':'AUTHENTICATED_BIDIRECTIONAL','expires_at':10**20,
         'local':{'interface':'radio_a','address':'169.254.1.2','physical_id':'a'},
         'remote_address':'169.254.1.3'}]}


def test_authenticated_inventory_deduplicates_physical_path_and_prefers_global():
    rows = MODULE.authenticated_interfaces(inventory())
    assert len(rows) == 2
    assert next(r for r in rows if r['physical_id']=='a')['address'] == '192.168.50.20'


def test_aliases_resolve_without_interface_names(monkeypatch):
    monkeypatch.setattr(MODULE, 'management_interfaces', lambda: {'management0'})
    config={'paths':{'wifi1':{'local_networks':['192.168.50.0/24']},
                            'wifi2':{'local_networks':['192.168.51.0/24']}}}
    rows=MODULE.resolve(config, inventory(), ['wifi1','wifi2'])
    assert [r['interface'] for r in rows] == ['radio_a','radio_b']


def test_management_interface_is_refused(monkeypatch):
    monkeypatch.setattr(MODULE, 'management_interfaces', lambda: {'radio_a'})
    config={'paths':{'wifi1':{'local_networks':['192.168.50.0/24']}}}
    try:
        MODULE.resolve(config, inventory(), ['wifi1'])
        assert False
    except PermissionError:
        pass
