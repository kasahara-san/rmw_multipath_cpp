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
