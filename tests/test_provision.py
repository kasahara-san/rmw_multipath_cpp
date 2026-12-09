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
