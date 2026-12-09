"""Saving node.json5 applies it: the watch units, its status and its guards."""
import importlib.util
import json
from pathlib import Path
import pwd
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'control'))
from multipath import provision as p
from multipath import launcher

spec = importlib.util.spec_from_file_location('apply_config', ROOT/'bringup/apply-config.py')
apply_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apply_config)


def test_the_watch_runs_the_apply_as_the_repository_user(tmp_path):
    user = pwd.struct_passwd(('robot', 'x', 1000, 1000, '', '/home/robot', '/bin/bash'))
    path_unit, service = p.watch_units(tmp_path/'node.json5', user, 'router')
    assert f'PathChanged={tmp_path}/node.json5' in path_unit
    assert '"SUDO_UID=1000"' in service and f'"RMW_MULTIPATH_CONFIG_FILE={tmp_path}/node.json5"' in service
    assert 'apply-config.py --role router' in service and 'Type=oneshot' in service


def test_status_shows_a_save_that_is_not_applied_yet(tmp_path):
    config, status = tmp_path/'node.json5', tmp_path/'status.json'
    config.write_text('{}\n')
    p.record_apply(config, 'applied', path=status)
    assert launcher._config_apply(config, status)['state'] == 'applied'
    config.write_text('{ node: {} }\n')
    assert launcher._config_apply(config, status)['state'] == 'pending'
    assert launcher._config_apply(config, tmp_path/'none.json')['state'] == 'NOT_INSTALLED'


def watch_state(tmp_path, monkeypatch, code='same'):
    monkeypatch.setattr(p, 'APPLY_STATE', tmp_path)
    monkeypatch.setattr(p, 'APPLY_STATUS', tmp_path/'status.json')
    monkeypatch.setattr(p, 'code_digest', lambda: 'same')
    (tmp_path/'code.sha256').write_text(code + '\n')
    config = tmp_path/'node.json5'
    config.write_text('{}\n')
    return config


def test_changed_programs_wait_for_sudo(tmp_path, monkeypatch):
    config = watch_state(tmp_path, monkeypatch, code='older')
    assert apply_config.apply_once(config, 'server') == 'blocked'
    assert 'sudo ./multipath omr' in json.loads((tmp_path/'status.json').read_text())['message']


def test_an_invalid_file_is_reported_and_not_applied(tmp_path, monkeypatch):
    config = watch_state(tmp_path, monkeypatch)
    config.write_text('{ node: { id: ')
    monkeypatch.setattr(apply_config.subprocess, 'Popen', None)  # must not run
    assert apply_config.apply_once(config, 'router') == 'invalid'
    assert apply_config.apply_once(config, 'router') == 'invalid'   # same content: no rerun


def test_an_applied_file_is_not_applied_again(tmp_path, monkeypatch):
    config = watch_state(tmp_path, monkeypatch)
    p.record_apply(config, 'applied')
    monkeypatch.setattr(apply_config.subprocess, 'Popen', None)
    assert apply_config.apply_once(config, 'server') == 'applied'


def test_status_survives_a_broken_save(tmp_path, monkeypatch):
    config = tmp_path/'node.json5'
    config.write_text('{ broken')
    monkeypatch.setattr(p, 'APPLY_STATUS', tmp_path/'status.json')
    p.record_apply(config, 'invalid', 'broken')
    result = launcher.status(str(config))
    assert 'config_error' in result and result['config_apply']['state'] == 'invalid'
