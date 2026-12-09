"""OMR L2 records must follow the QEMU process that owns the hot-plugged NICs."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.omr_links import Links  # noqa: E402


def links(tmp_path, include):
    worker = Links.__new__(Links)
    worker.settings = {'include': include, 'exclude': ['wlan0']}
    worker.state = tmp_path
    worker.carriers = {'mpaaa': True}
    worker.pid = None
    worker.resources = {'mpaaa': {'interface': 'enx1'}, 'mpbbb': {'interface': 'enx9'}}
    return worker


def test_records_of_another_qemu_process_are_dropped(tmp_path):
    worker = links(tmp_path, ['enx1', 'enx9'])
    worker.forget_stale(100)                       # first QEMU seen: nothing recorded for it
    assert worker.resources == {} and worker.carriers == {}
    worker.resources = {'mpaaa': {'interface': 'enx1'}}
    worker.forget_stale(100)                       # same process: kept
    assert worker.resources == {'mpaaa': {'interface': 'enx1'}}


def test_a_restarted_service_keeps_records_of_the_running_qemu(tmp_path):
    worker = links(tmp_path, ['enx1', 'enx9'])
    worker.forget_stale(100)
    restarted = links(tmp_path, ['enx1', 'enx9'])  # same QEMU, new service process
    restarted.forget_stale(100)
    assert set(restarted.resources) == {'mpaaa', 'mpbbb'}
    restarted.forget_stale(200)                    # the appliance itself restarted
    assert restarted.resources == {}


def test_nics_no_longer_included_are_forgotten(tmp_path):
    worker = links(tmp_path, ['enx1'])
    (tmp_path / 'qemu.json').write_text('{"pid": 100}')
    worker.forget_stale(100)
    assert set(worker.resources) == {'mpaaa'}


def test_a_new_guest_nic_joins_the_vpn_paths_once(monkeypatch):
    from multipath import omr_links
    worker = omr_links.Links.__new__(omr_links.Links)
    worker.ssh = ['ssh', 'vm']; worker.vpn_paths = None
    sent = []
    class Done:
        def __init__(self, stdout='', returncode=0):
            self.stdout, self.returncode = stdout, returncode
    def run(argv, **kwargs):
        sent.append((argv[-1], kwargs.get('input')))
        return Done("eth1 eth2\n") if 'uci -q get' in argv[-1] else Done()
    monkeypatch.setattr(omr_links.subprocess, 'run', run)
    link = lambda name, up=True: {'guest_interface': name, 'carrier': up}
    worker.sync_vpn_paths([link('eth1'), link('eth2')])
    assert len(sent) == 1                       # read the list, nothing to add
    worker.sync_vpn_paths([link('eth1'), link('eth2', False), link('eth10')])
    script = sent[-1][1]
    assert 'add_list multipath_mqvpn.multipath.path=eth10' in script
    assert script.index('path=eth2') < script.index('path=eth10')   # unplugged names stay
    assert '/etc/init.d/multipath-mqvpn restart' in script
    count = len(sent)
    worker.sync_vpn_paths([link('eth1'), link('eth10')])
    assert len(sent) == count                   # known names never restart the VPN
