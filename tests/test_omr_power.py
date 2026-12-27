"""`multipath omr-stop` / `omr-start`: order, retired units and leftovers."""
import fnmatch
import importlib.util
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('omr_power', ROOT/'bringup/omr-power.py')
power = importlib.util.module_from_spec(spec)
spec.loader.exec_module(power)

CONTAINER = 'systemd-nspawn@rmw-omr-server.service'


class Systemd:
    """units: name -> [enabled, active]"""
    def __init__(self, units, stuck=()):
        self.units, self.stuck, self.calls = units, stuck, []

    def __call__(self, verb, *argv):
        out, code = '', 0
        if verb == 'show':
            unit = self.units.get(argv[-1])
            out = ('loaded' if unit else 'not-found') if argv[1] == 'LoadState' else \
                  ('active' if unit and unit[1] else 'inactive')
        elif verb in ('list-unit-files', 'list-units'):
            out = '\n'.join(f'{u} x' for u in self.units if fnmatch.fnmatch(u, argv[-1]))
        elif verb in ('is-enabled', 'is-active'):
            code = 0 if self.units[argv[-1]][verb == 'is-active'] else 1
        else:
            self.calls.append((verb, list(argv)))
            for unit in argv:
                if unit not in self.stuck:
                    self.units[unit][1] = verb == 'start'
        return subprocess.CompletedProcess(argv, code, out, '')


def control_pc():
    return {name: [True, True] for name in (
        'rmw-multipath-apply.path', 'rmw-multipath-omr.service', 'multipath-backend-robot.service',
        'multipath-peer-network.service', 'multipath-server-l2.service', 'multipath-ss-auto-server.service',
        'multipath-mqvpn-auto-server-robot-a.service', CONTAINER,
        'rmw-multipath-omr-server-network.service', 'multipath-addresses.service')} | {
        'rmw-multipath-apply.service': [True, False],          # static: is-enabled succeeds
        'multipath-mqvpn-auto-server.service': [False, False],  # retired when a second robot joined
        'multipath-server-autoip-0011223344.service': [False, True]}


def test_stop_ends_managers_before_what_they_manage(monkeypatch):
    systemd = Systemd(control_pc()); monkeypatch.setattr(power, 'systemctl', systemd)
    power.stop()
    assert not any(active for _, active in systemd.units.values())
    order = {unit: i for i, (_, units) in enumerate(systemd.calls) for unit in units}
    assert order['rmw-multipath-apply.path'] < order['multipath-peer-network.service'] \
        < order['multipath-server-l2.service'] < order['multipath-server-autoip-0011223344.service'] \
        < order[CONTAINER]


def test_start_leaves_retired_and_owned_units_alone(monkeypatch):
    systemd = Systemd(control_pc()); monkeypatch.setattr(power, 'systemctl', systemd)
    power.stop(); systemd.calls.clear(); power.start()
    started = {unit for _, units in systemd.calls for unit in units}
    assert {CONTAINER, 'rmw-multipath-apply.path', 'multipath-mqvpn-auto-server-robot-a.service'} <= started
    assert not started & {'multipath-mqvpn-auto-server.service', 'rmw-multipath-apply.service',
                          'multipath-server-autoip-0011223344.service'}


def test_problems_are_reported(monkeypatch):
    monkeypatch.setattr(power, 'systemctl', Systemd({}))
    with pytest.raises(SystemExit, match='nothing to stop'):
        power.stop()
    with pytest.raises(SystemExit, match='nothing to start'):
        power.start()
    monkeypatch.setattr(power, 'systemctl', Systemd(control_pc(), stuck={CONTAINER}))
    with pytest.raises(SystemExit, match='still running: ' + CONTAINER):
        power.stop()


def test_every_installed_unit_is_covered():
    import re
    installed = set()
    for path in (ROOT/'bringup').glob('*'):
        if path.is_file() and not path.name.startswith('long-evaluation') and path.name != 'omr-power.py':
            installed |= set(re.findall(r'/etc/systemd/system/((?:rmw-)?multipath[a-z0-9-]+\.service)',
                                        path.read_text(errors='ignore')))
    patterns = [pattern for group in power.GROUPS for pattern in group]
    assert len(installed) >= 7
    assert not [u for u in installed if not any(fnmatch.fnmatch(u, x) for x in patterns)]
