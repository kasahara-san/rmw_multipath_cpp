#!/usr/bin/env python3
"""Install the root singleton that reconciles approved physical OMR L2 NICs."""
import argparse
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

ROOT=Path(__file__).resolve().parents[1]


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--profile',required=True,type=Path)
    p.add_argument('--autoip-runtime',type=Path)
    a=p.parse_args()
    if os.geteuid():raise PermissionError('initial OMR interface enrollment requires root')
    sys.path.insert(0,str(ROOT/'control'))
    from multipath.omr_links import Links,root_file
    root_file(a.profile)
    settings=json.loads(a.profile.read_text())
    allowed={'include','exclude','qemu_unit','qemu_uid','qemu_executable',
             'qemu_monitor','address_status','ssh','state_directory','runtime_status',
             'routed_dhcp'}
    if set(settings)-allowed:raise ValueError('unknown OMR L2 delegation setting')
    if (settings.get('state_directory') != '/var/lib/multipath-omr-links' or
            settings.get('runtime_status') != '/run/multipath-omr-links/status.json'):
        raise ValueError('OMR L2 state paths must match the protected systemd directories')
    worker=Links(a.profile)
    package=Path('/usr/local/lib/multipath-omr-links')
    package.mkdir(exist_ok=True)
    if package.stat().st_uid!=0:raise PermissionError('runtime directory must be root-owned')
    package.chmod(0o755)
    for name in ('__init__.py','omr_links.py','omr_l2.py'):
        shutil.copyfile(ROOT/'control/multipath'/name,package/name)
        (package/name).chmod(0o644)
    profile=Path('/etc/multipath/omr-links.json');profile.parent.mkdir(exist_ok=True)
    if profile.exists() and json.loads(profile.read_text())!=settings:
        raise FileExistsError('review the installed root delegation before changing it')
    profile.write_text(json.dumps(settings,indent=2)+'\n');profile.chmod(0o600)
    buffer=io.BytesIO()
    with tarfile.open(fileobj=buffer,mode='w') as tar:
        for source,target in [('omr-l2-sync','usr/libexec/rmw-multipath/l2-sync'),
                ('omr-multipath-addresses','etc/init.d/multipath-addresses'),
                ('omr-autoip-hook.sh','usr/libexec/rmw-multipath-autoip/autoip-action.sh')]:
            data=(ROOT/'bringup'/source).read_bytes();entry=tarfile.TarInfo(target)
            entry.size=len(data);entry.mode=0o755;tar.addfile(entry,io.BytesIO(data))
        if a.autoip_runtime:
            for path in ('launch','program','ld.so','RUNTIME.json'):
                if not (a.autoip_runtime/path).is_file():raise ValueError('incomplete private autoip runtime')
            tar.add(a.autoip_runtime,arcname='usr/libexec/rmw-multipath-autoip')
    subprocess.run(worker.ssh+['tar -xf - -C /'],input=buffer.getvalue(),check=True)
    guest='''set -e
test -x /usr/libexec/rmw-multipath-autoip/launch
if [ ! -f /etc/config/multipath ]; then (umask 077; : > /etc/config/multipath); fi
uci set firewall.multipath_auto=zone
uci set firewall.multipath_auto.name=mpauto
uci set firewall.multipath_auto.input=REJECT
uci set firewall.multipath_auto.output=ACCEPT
uci set firewall.multipath_auto.forward=REJECT
uci commit firewall
/etc/init.d/multipath-addresses enable
'''
    subprocess.run(worker.ssh+['sh -s'],input=guest,text=True,check=True)
    launcher=Path('/usr/local/libexec/multipath-omr-links')
    launcher.write_text('''#!/usr/bin/python3
import argparse,importlib.util,sys
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-omr-links/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-omr-links'])
module=importlib.util.module_from_spec(spec);sys.modules['multipath']=module;spec.loader.exec_module(module)
from multipath.omr_links import main
p=argparse.ArgumentParser();p.add_argument('--profile',required=True);main(p.parse_args().profile)
''');launcher.chmod(0o755)
    unit=Path('/etc/systemd/system/multipath-omr-links.service')
    unit.write_text('''[Unit]
Description=Multipath OMR physical L2 interfaces and automatic addressing
After=multipath-addresses.service '''+settings['qemu_unit']+'''
Wants=multipath-addresses.service
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/bin/python3 -I /usr/local/libexec/multipath-omr-links --profile /etc/multipath/omr-links.json
Restart=on-failure
RestartSec=3
RuntimeDirectory=multipath-omr-links
RuntimeDirectoryMode=0755
StateDirectory=multipath-omr-links
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/run/multipath-omr-links /var/lib/multipath-omr-links
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
[Install]
WantedBy=multi-user.target
''')
    subprocess.run(['systemctl','daemon-reload'],check=True)
    subprocess.run(['systemctl','enable','--now',unit.name],check=True)
    print('Enabled singleton OMR L2 reconciliation; application services were not restarted.')


if __name__=='__main__':main()
