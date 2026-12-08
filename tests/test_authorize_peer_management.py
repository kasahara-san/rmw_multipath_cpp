"""The SSH enrollment helper only widens the selected restricted key."""
import base64
import importlib.util
from pathlib import Path
import os
import pytest

path=Path(__file__).resolve().parents[1]/'bringup/authorize-peer-management.py'
spec=importlib.util.spec_from_file_location('authorize_peer_management',path)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


def key(byte):
    blob=base64.b64encode(bytes([byte])*32).decode()
    return blob,module.fingerprint(blob)


def test_selected_restricted_key_is_updated_idempotently(tmp_path):
    blob,wanted=key(1);other,_=key(2);target=tmp_path/'authorized_keys'
    target.write_text('ssh-ed25519 '+other+' unrestricted\nrestrict,from="192.168.60.20" ssh-ed25519 '+blob+' managed\n')
    target.chmod(0o600)
    assert module.update(target,wanted,['169.254.0.0/16'])==['169.254.0.0/16']
    assert module.update(target,wanted,['169.254.0.0/16'])==[]
    text=target.read_text();assert 'from="192.168.60.20,169.254.0.0/16"' in text
    assert text.splitlines()[0]=='ssh-ed25519 '+other+' unrestricted'
    assert target.with_name('authorized_keys.before-multipath-management').exists()


def test_unrestricted_or_forced_command_key_is_never_selected(tmp_path):
    blob,wanted=key(3);target=tmp_path/'authorized_keys'
    target.write_text('from="192.168.60.20" ssh-ed25519 '+blob+' open\n'
        'restrict,from="192.168.60.20",command="true" ssh-ed25519 '+blob+' command\n')
    target.chmod(0o600)
    with pytest.raises(ValueError,match='exactly one'):
        module.update(target,wanted,['169.254.0.0/16'])
    assert '169.254' not in target.read_text()
