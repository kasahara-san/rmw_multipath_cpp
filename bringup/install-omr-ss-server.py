#!/usr/bin/env python3
"""Run a root-enrolled Shadowsocks server in the approved OMR namespace.

Use fetch-shadowsocks-server.py for the pinned Rust server. Old libev
anti-fragmentation logic can reject a valid large initial AEAD record.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--profile', required=True, type=Path)
    a = p.parse_args()
    if os.geteuid():
        raise PermissionError('initial server enrollment requires root')
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.omr_links import root_file
    from multipath.server_l2 import ServerLinks
    settings = json.loads(root_file(a.profile, True).read_text())
    if set(settings) != {'l2_profile', 'binary', 'configuration'}:
        raise ValueError('invalid Shadowsocks namespace delegation')
    worker = ServerLinks(settings['l2_profile']); leader, _ = worker.leader()
    # The server is executed with the OMR container's mount/root namespace.
    # Install the reviewed host artifacts into that root explicitly; merely
    # checking for the same pathname inside the container makes a clean
    # deployment impossible and could accidentally adopt an unrelated file.
    for key in ('binary', 'configuration'):
        source = root_file(settings[key], private=key == 'configuration')
        relative = Path(settings[key]).relative_to('/')
        target = Path('/proc') / str(leader) / 'root' / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_name(target.name + '.pending')
        pending.write_bytes(source.read_bytes())
        pending.chmod(0o600 if key == 'configuration' else 0o755)
        pending.replace(target)
        worker.namespace_file(leader, settings[key], private=key == 'configuration')
    unit = Path('/etc/systemd/system/multipath-ss-auto-server.service')
    profile = Path('/etc/multipath/ss-server.json')
    backup = Path('/var/lib/multipath-shared-server/install-backups')/str(time.time_ns())
    backup.mkdir(parents=True, mode=0o700)
    for path in (unit, profile):
        if path.exists():
            shutil.copy2(path, backup/path.name)
            (backup/path.name).chmod(0o600)
    profile.write_text(json.dumps(settings, indent=2)+'\n'); profile.chmod(0o600)
    # Root-owned code snapshot, never imports a writable ROS workspace.
    package = Path('/usr/local/lib/multipath-server-l2')
    shutil.copyfile(ROOT/'control/multipath/server_l2.py', package/'server_l2.py')
    (package/'server_l2.py').chmod(0o644)
    launcher = Path('/usr/local/libexec/multipath-ss-namespace')
    launcher.write_text('''#!/usr/bin/python3
import importlib.util,sys,json,os
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-server-l2/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-server-l2'])
m=importlib.util.module_from_spec(spec);sys.modules['multipath']=m;spec.loader.exec_module(m)
from multipath.server_l2 import ServerLinks
from multipath.omr_links import root_file
s=json.loads(root_file('/etc/multipath/ss-server.json',True).read_text())
w=ServerLinks(s['l2_profile']);p,inode=w.leader()
for key in ('binary','configuration'):w.namespace_file(p,s[key],private=key=='configuration')
os.execv('/usr/bin/nsenter',['nsenter','-t',str(p),'-n','-m','-r','--',s['binary'],'-c',s['configuration']])
'''); launcher.chmod(0o755)
    unit.write_text('''[Unit]
Description=Managed Shadowsocks MPTCP server in the approved OMR namespace
After=multipath-server-l2.service '''+worker.settings['unit']+'''
Wants=multipath-server-l2.service
BindsTo='''+worker.settings['unit']+'''
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/local/libexec/multipath-ss-namespace
Restart=on-failure
RestartSec=2
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
[Install]
WantedBy=multi-user.target '''+worker.settings['unit']+'''
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', unit.name], check=True)
    print('Enabled the separate managed Shadowsocks instance; comparison server and ROS processes retained.')


if __name__ == '__main__':
    main()
