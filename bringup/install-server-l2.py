#!/usr/bin/env python3
"""Enroll physical endpoints in an existing OMR server container, without restart."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid():
        raise PermissionError('initial server L2 enrollment requires root')
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.omr_links import root_file
    from multipath.server_l2 import ServerLinks
    root_file(args.profile)
    worker = ServerLinks(args.profile)
    worker.leader()  # Validate the existing service before modifying files.
    for program in ('nsenter', 'avahi-autoipd', 'ip', 'systemd-run', 'machinectl'):
        if not shutil.which(program):
            raise RuntimeError('missing required OS program: '+program)
    settings = worker.settings
    package = Path('/usr/local/lib/multipath-server-l2')
    package.mkdir(exist_ok=True)
    root_file(package); package.chmod(0o755)
    for name in ('__init__.py', 'server_l2.py', 'omr_links.py', 'omr_l2.py'):
        shutil.copyfile(ROOT/'control/multipath'/name, package/name)
        (package/name).chmod(0o644)
    profile = Path('/etc/multipath/server-l2.json')
    profile.parent.mkdir(exist_ok=True)
    if profile.exists() and json.loads(profile.read_text()) != settings:
        raise FileExistsError('review the installed root delegation before changing it')
    profile.write_text(json.dumps(settings, indent=2)+'\n'); profile.chmod(0o600)
    launcher = Path('/usr/local/libexec/multipath-server-l2')
    launcher.write_text('''#!/usr/bin/python3
import argparse,importlib.util,sys
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-server-l2/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-server-l2'])
module=importlib.util.module_from_spec(spec);sys.modules['multipath']=module;spec.loader.exec_module(module)
from multipath.server_l2 import main
p=argparse.ArgumentParser();p.add_argument('--profile',required=True);main(p.parse_args().profile)
'''); launcher.chmod(0o755)
    unit = Path('/etc/systemd/system/multipath-server-l2.service')
    unit.write_text('''[Unit]
Description=Multipath OMR server physical L2 endpoints
After=multipath-addresses.service '''+settings['unit']+'''
Wants=multipath-addresses.service
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /usr/local/libexec/multipath-server-l2 --profile /etc/multipath/server-l2.json
Restart=on-failure
RestartSec=3
RuntimeDirectory=multipath-server-l2
RuntimeDirectoryMode=0755
StateDirectory=multipath-server-l2
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/run/multipath-server-l2 /var/lib/multipath-server-l2
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
[Install]
WantedBy=multi-user.target
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', unit.name], check=True)
    print('Enabled server L2 singleton; physical parents and application services remain running.')


if __name__ == '__main__':
    main()
