"""`multipath setup` and `multipath omr` rebuild install/ after the sources change."""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath import provision as p


def checkout(tmp_path):
    (tmp_path/'control/multipath').mkdir(parents=True)
    (tmp_path/'control/multipath/config.py').write_text('A = 1\n')
    (tmp_path/'ros2_ws/src/pkg').mkdir(parents=True)
    (tmp_path/'ros2_ws/src/pkg/router.cpp').write_text('int main() {}\n')
    (tmp_path/'bringup').mkdir()
    return tmp_path


def build(root):
    binary = root/'install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd'
    binary.parent.mkdir(parents=True); binary.write_text('')
    package = root/'install/rmw_multipath_cpp/local/lib/python3.10/dist-packages/multipath'
    package.mkdir(parents=True)
    (package/'config.py').write_bytes((root/'control/multipath/config.py').read_bytes())
    (package/'_source.py').write_text('generated\n')
    (root/'install/.built').write_text('')
    return package


def test_build_is_current_until_a_source_changes(tmp_path, monkeypatch):
    root = checkout(tmp_path)
    monkeypatch.setattr(p, 'ROOT', root); monkeypatch.setattr(p, 'BRINGUP', root/'bringup')
    assert p.build_stale() == 'it was never built'
    package = build(root)
    assert p.build_stale() is None
    (root/'control/multipath/config.py').write_text('A = 2\n')
    assert p.build_stale() == 'the Python sources changed'
    (package/'config.py').write_text('A = 2\n')
    (root/'control/multipath/new.py').write_text('')
    assert p.build_stale() == 'the Python sources changed'
    (package/'new.py').write_text('')
    assert p.build_stale() is None
    later = (root/'install/.built').stat().st_mtime + 10
    os.utime(root/'ros2_ws/src/pkg/router.cpp', (later, later))
    assert p.build_stale() == 'the C++ sources changed'


class Completed:
    def __init__(self, stdout='', returncode=0):
        self.stdout, self.returncode = stdout, returncode


def test_missing_packages_follow_the_role(monkeypatch):
    installed = {'git', 'cmake', 'qemu-utils'}
    def fake(argv, **kwargs):
        name = argv[-1]
        return Completed('install ok installed' if name in installed else '', 0 if name in installed else 1)
    monkeypatch.setattr(p.subprocess, 'run', fake)
    common = p.missing_packages()
    assert 'git' not in common and 'python3-json5' in common and 'openssh-server' not in common
    robot = p.missing_packages('router')
    assert 'openssh-server' in robot and 'qemu-utils' not in robot and 'debootstrap' not in robot
    assert 'debootstrap' in p.missing_packages('server')


def test_data_nics_never_take_the_default_route(monkeypatch):
    calls = []
    def fake(argv, **kwargs):
        calls.append(list(argv))
        if argv[:3] == ['nmcli', '-g', 'GENERAL.CONNECTION']:
            return Completed({'enx1': 'wired-1\n', 'enx2': 'wired-2\n', 'usb0': ''}[argv[-1]])
        if argv[:2] == ['nmcli', '-g']:
            return Completed('yes\ndisabled\nno\n' if argv[-1] == 'wired-2' else 'no\nauto\nno\n')
        if argv[:2] == ['ip', '-j']:
            return Completed('[{"dst": "default"}]')
        return Completed()
    monkeypatch.setattr(p.subprocess, 'run', fake)
    import pytest
    with pytest.raises(SystemExit, match='usb0 holds a default route'):
        p.ensure_data_nics(['enx1', 'enx2', 'usb0'])
    modified = [c for c in calls if c[:3] == ['nmcli', 'connection', 'modify']]
    assert modified == [['nmcli', 'connection', 'modify', 'wired-1',
                         'ipv4.never-default', 'yes', 'ipv6.never-default', 'yes']]
    assert ['nmcli', 'device', 'reapply', 'enx1'] in calls


def test_auto_interfaces_cover_later_nics(tmp_path, monkeypatch):
    net = tmp_path/'net'
    for name, wireless in [('eno1', False), ('enx1', False), ('wlp1', True), ('veth0', False),
                           ('wwan0', False)]:
        (net/name).mkdir(parents=True)
        (net/name/'type').write_text('1\n')
        (net/name/'uevent').write_text('DEVTYPE=wwan\n' if name == 'wwan0' else 'INTERFACE=%s\n' % name)
        (net/name/'flags').write_text('0x1082\n' if name == 'wwan0' else '0x1003\n')
        if name != 'veth0':
            (net/name/'device').mkdir()
        if wireless:
            (net/name/'wireless').mkdir()
    real = p.Path
    monkeypatch.setattr(p, 'Path', lambda value: net if value == '/sys/class/net' else real(value))
    omr = {'interfaces': 'auto', 'management_interfaces': ['eno1']}
    assert p.data_interfaces(omr) == (['*'], ['enx1', 'wlp1'])
    assert p.data_interfaces(omr, wired_only=True) == (['*'], ['enx1'])
    fixed = {'interfaces': ['enx1'], 'management_interfaces': ['eno1']}
    assert p.data_interfaces(fixed) == (['enx1'], ['enx1'])
