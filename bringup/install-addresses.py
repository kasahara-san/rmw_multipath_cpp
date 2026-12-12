#!/usr/bin/env python3
"""Initial administrator delegation for automatic physical-NIC addressing."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('initial interface delegation requires an administrator')
    settings = json.loads(args.profile.read_text())
    if set(settings)-{'include', 'exclude', 'management_interfaces', 'dhcp',
                     'table_start', 'table_end', 'rule_priority_start', 'allow_default_route_interfaces',
                     'networkmanager_autoconnect', 'data_never_default', 'wired_only'}:
        raise ValueError('unknown IP acquisition setting')
    if not settings.get('include') or not all(isinstance(p, str) for p in settings['include']):
        raise ValueError('approved interface patterns are required')
    if not isinstance(settings.get('allow_default_route_interfaces', []), list) or any(
            not isinstance(p, str) or not p or '/' in p for p in settings.get('allow_default_route_interfaces', [])):
        raise ValueError('default-route WAN admission requires explicit interface names')
    if type(settings.get('data_never_default', False)) is not bool:
        raise ValueError('data_never_default must be boolean')
    if type(settings.get('wired_only', False)) is not bool:
        raise ValueError('wired_only must be boolean')
    if type(settings.get('networkmanager_autoconnect', False)) is not bool:
        raise ValueError('networkmanager_autoconnect must be boolean')
    if not shutil.which('avahi-autoipd'):
        raise RuntimeError('install avahi-autoipd using the OS package manager first')
    private = Path('/usr/local/lib/multipath-addresses')
    private.mkdir(exist_ok=True)
    for source, name in [(ROOT/'control/multipath/addressing.py', 'addressing.py'),
                         (ROOT/'bringup/autoip-action.sh', 'autoip-action.sh')]:
        target = private/name
        shutil.copyfile(source, target)
        target.chmod(0o755 if name.endswith('.sh') else 0o644)
    config = Path('/etc/multipath/addressing.json')
    config.parent.mkdir(exist_ok=True)
    if config.exists() and json.loads(config.read_text()) != settings:
        raise FileExistsError('review the existing delegation before replacing it')
    config.write_text(json.dumps(settings, indent=2)+'\n')
    config.chmod(0o600)
    unit = Path('/etc/systemd/system/multipath-addresses.service')
    unit.write_text('''[Unit]
Description=Multipath physical NIC DHCP and IPv4 Link-Local acquisition
After=NetworkManager.service network.target
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=/usr/bin/python3 /usr/local/lib/multipath-addresses/addressing.py --profile /etc/multipath/addressing.json --state /var/lib/multipath-addresses --hook /usr/local/lib/multipath-addresses/autoip-action.sh --status /run/multipath-addresses/status.json
Restart=on-failure
RestartSec=3
KillMode=mixed
TimeoutStopSec=15
RuntimeDirectory=multipath-addresses
RuntimeDirectoryMode=0755
StateDirectory=multipath-addresses
StateDirectoryMode=0700
UMask=0077

[Install]
WantedBy=multi-user.target
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', unit.name], check=True)
    print('Enabled physical NIC acquisition; existing addresses/profiles/default routes preserved.')


if __name__ == '__main__':
    main()
