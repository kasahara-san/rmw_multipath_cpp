#!/usr/bin/env python3
"""Persist a shared MQVPN server in an existing OMR server namespace.

The root profile references already provisioned private credentials. It does
not expose a control socket on the physical network or restart the container.

With --instance NAME, one server per robot is installed side by side:
/etc/multipath/shared-server-NAME.json and
multipath-mqvpn-auto-server-NAME.service.  Without it, the single-robot names
are used unchanged.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(); p.add_argument('--profile', required=True, type=Path)
    p.add_argument('--instance', help='robot node id; installs one server per robot')
    args = p.parse_args()
    if args.instance is not None and not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', args.instance):
        raise ValueError('invalid server instance name')
    suffix = '' if args.instance is None else '-'+args.instance
    if os.geteuid():
        raise PermissionError('shared server enrollment requires root')
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.omr_links import root_file
    from multipath.server_l2 import ServerLinks
    settings = json.loads(root_file(args.profile, True).read_text())
    required = {'l2_profile', 'binary', 'configuration', 'return_route'}
    if not required <= set(settings) or set(settings)-required-{'protocol_overrides'}:
        raise ValueError('invalid shared server profile')
    if 'protocol_overrides' in settings:
        override = Path(settings['protocol_overrides'])
        if not override.is_absolute() or '..' in override.parts:
            raise ValueError('protocol override path must be absolute')
        if override.exists():
            root_file(override, True)
    worker = ServerLinks(settings['l2_profile']); worker.leader()
    root_file(settings['binary']); root_file(settings['configuration'], True)
    route = settings['return_route']
    if set(route) != {'destination', 'gateway', 'interface'}:
        raise ValueError('invalid delegated overlay return route')
    network = ipaddress.IPv4Network(route['destination'])
    if network.prefixlen < 24 or network.is_link_local or network.is_loopback or network.is_multicast:
        raise ValueError('only a narrow non-link-local overlay pool can be routed via the management veth')
    ipaddress.IPv4Address(route['gateway'])
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', route['interface']):
        raise ValueError('invalid approved overlay bridge')
    state = Path('/var/lib/multipath-shared-server'); state.mkdir(mode=0o700, exist_ok=True)
    backup = state/'install-backups'/str(time.time_ns()); backup.mkdir(parents=True, mode=0o700)
    profile = Path('/etc/multipath/shared-server'+suffix+'.json')
    unit = Path('/etc/systemd/system/multipath-mqvpn-auto-server'+suffix+'.service')
    for path in (profile, unit):
        if path.exists():
            shutil.copyfile(path, backup/path.name); (backup/path.name).chmod(0o600)
    profile.write_text(json.dumps(settings, indent=2)+'\n'); profile.chmod(0o600)
    launcher = Path('/usr/local/libexec/multipath-mqvpn-namespace')
    # Installed code is protected from ordinary-user workspace edits.
    for name in ('protocol_control.py', 'peer_discovery.py'):
        target = Path('/usr/local/lib/multipath-server-l2')/name
        shutil.copyfile(ROOT/'control/multipath'/name, target); target.chmod(0o644)
    launcher.write_text('''#!/usr/bin/python3
import importlib.util,sys,os,json,subprocess
from pathlib import Path
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-server-l2/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-server-l2'])
m=importlib.util.module_from_spec(spec);sys.modules['multipath']=m;spec.loader.exec_module(m)
from multipath.server_l2 import ServerLinks
from multipath.omr_links import root_file
from multipath.protocol_control import effective_mqvpn
profile=sys.argv[1] if len(sys.argv)>1 else '/etc/multipath/shared-server.json'
if not profile.startswith('/etc/multipath/shared-server') or '..' in profile:
 raise SystemExit('unexpected shared server profile')
s=json.loads(root_file(profile,True).read_text())
p,inode=ServerLinks(s['l2_profile']).leader()
root_file(s['binary']);root_file(s['configuration'],True)
r=s['return_route']
subprocess.run(['ip','route','replace',r['destination'],'via',r['gateway'],'dev',r['interface'],'proto','187'],check=True)
configuration=s['configuration']
if s.get('protocol_overrides'):
 configuration=effective_mqvpn(configuration,s['protocol_overrides'],os.environ.get('RUNTIME_DIRECTORY','/run/multipath-shared-server')+'/effective.conf')
os.execv('/usr/bin/nsenter',['nsenter','-t',str(p),'-n','--',s['binary'],'--config',configuration])
'''); launcher.chmod(0o755)
    unit.write_text('''[Unit]
Description=OMR shared MQVPN server with physical L2 endpoints'''+(' for '+args.instance if args.instance else '')+'''
After=multipath-server-l2.service '''+worker.settings['unit']+'''
Wants=multipath-server-l2.service
BindsTo='''+worker.settings['unit']+'''
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/local/libexec/multipath-mqvpn-namespace '''+str(profile)+'''
Restart=on-failure
RestartSec=2
UMask=0077
RuntimeDirectory=multipath-shared-server'''+suffix+'''
RuntimeDirectoryMode=0700
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
[Install]
WantedBy=multi-user.target '''+worker.settings['unit']+'''
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', unit.name], check=True)
    subprocess.run(['systemctl', 'restart', unit.name], check=True)
    print('Enabled the shared namespaced server; rollback copies are root-private. Application processes were not restarted.')


if __name__ == '__main__':
    main()
