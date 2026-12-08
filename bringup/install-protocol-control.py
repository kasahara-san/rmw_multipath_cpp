#!/usr/bin/env python3
"""Enroll common protocol selection into existing root-owned OMR services.

Initial administrator operation only. The normal policy/GUI supplies selectors,
never SSH keys, unit names, executable paths or sysctl names.
"""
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
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--peer-profile', required=True, type=Path)
    p.add_argument('--shared-server-profile', type=Path)
    p.add_argument('--backend-profile', type=Path)
    p.add_argument('--backend-package', type=Path)
    p.add_argument('--backend-unit')
    p.add_argument('--port-start', type=int)
    p.add_argument('--port-end', type=int)
    p.add_argument('--ros-uid', type=int)
    p.add_argument('--router-executable', type=Path)
    a = p.parse_args()
    if os.geteuid():
        raise PermissionError('initial protocol enrollment requires root')
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.omr_links import Links, root_file
    from multipath.peer_discovery import validate_settings
    peer = json.loads(root_file(a.peer_profile, True).read_text())
    validate_settings(peer['discovery'])
    pool = None
    if a.port_start is not None or a.port_end is not None:
        if a.port_start is None or a.port_end is None or not 1024 <= a.port_start <= a.port_end <= 65535 or not 32 <= a.port_end-a.port_start+1 <= 64:
            raise ValueError('port enrollment needs a range of 32..64 unprivileged ports')
        pool = list(range(a.port_start, a.port_end+1))
    backup = Path('/var/lib/multipath-protocol-install')/str(time.time_ns())
    backup.mkdir(parents=True, mode=0o700)
    def save(path):
        path = Path(path)
        if path.exists():
            root_file(path)
            target = backup/(path.name+'.before')
            shutil.copyfile(path, target); target.chmod(0o600)
    def write(path, value):
        path = Path(path); save(path)
        temporary = path.with_suffix('.protocol-pending')
        temporary.write_text(json.dumps(value, indent=2)+'\n'); temporary.chmod(0o600)
        temporary.replace(path)
    if peer['role'] == 'server':
        if not a.shared_server_profile or a.backend_profile or a.backend_package or a.backend_unit:
            raise ValueError('server enrollment requires only --shared-server-profile')
        shared = json.loads(root_file(a.shared_server_profile, True).read_text())
        writers = [peer['transport_peer_id']] if peer.get('transport_peer_id') else peer['discovery']['approved_peer_ids']
        if len(writers) != 1:
            raise ValueError('select one approved transport_peer_id as the protocol coordinator')
        override = str(Path(peer['state_directory'])/'protocol-overrides.json')
        previous_shared = dict(shared)
        shared['protocol_overrides'] = override
        previous_control = peer.get('protocol_control', {})
        peer['protocol_control'] = dict(writers=writers, override_file=override,
            shared_server_profile=str(a.shared_server_profile.resolve()),
            shadowsocks_unit='multipath-ss-auto-server.service')
        if pool:
            if a.ros_uid is None or a.ros_uid <= 0 or not a.router_executable:
                raise ValueError('server ports require the ROS uid and protected router executable')
            root_file(a.router_executable)
            peer['firewall_forward']['ports'] = pool
            peer['protocol_control']['ports'] = dict(ports=pool, ros_uid=a.ros_uid,
                bind_address=peer['firewall_forward']['destination'],
                router_executable=str(a.router_executable.absolute()))
        elif previous_control.get('ports'):
            peer['protocol_control']['ports'] = previous_control['ports']
        # This launcher update intentionally restarts only the shared server.
        if shared != previous_shared or not Path('/usr/local/libexec/multipath-mqvpn-namespace').exists():
            write(a.shared_server_profile, shared)
            subprocess.run([sys.executable, str(ROOT/'bringup/install-omr-shared-server.py'),
                            '--profile', str(a.shared_server_profile)], check=True)
        write(a.peer_profile, peer)
        subprocess.run([sys.executable, str(ROOT/'bringup/install-peer-network.py'),
                        '--profile', str(a.peer_profile)], check=True)
        subprocess.run(['systemctl', 'restart', 'multipath-peer-network.service'], check=True)
    elif peer['role'] == 'client':
        if not all((a.backend_profile, a.backend_package, a.backend_unit)) or a.shared_server_profile:
            raise ValueError('client enrollment requires a backend profile, package and unit')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+\.service', a.backend_unit):
            raise ValueError('invalid enrolled backend unit')
        backend = json.loads(root_file(a.backend_profile, True).read_text())
        if 'omr_shared' not in backend:
            raise ValueError('select an existing shared OMR backend profile')
        root_file(a.backend_package)
        for path in (ROOT/'control/multipath').glob('*.py'):
            target = a.backend_package/path.name
            if target.exists():
                root_file(target)
        links = Links(backend['omr_shared']['l2_profile'])
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w') as tar:
            for source, target in [('omr-protocols', 'usr/libexec/rmw-multipath/protocols'),
                                   ('omr-class-proxies', 'etc/init.d/multipath-class-proxies')]:
                data = (ROOT/'bringup'/source).read_bytes(); entry = tarfile.TarInfo(target)
                entry.mode = 0o755; entry.size = len(data); tar.addfile(entry, io.BytesIO(data))
        remote_backup = '/root/rmw-multipath-backup/protocol-'+str(time.time_ns())
        subprocess.run(links.ssh+['umask 077; mkdir -p '+remote_backup+
            '; cp /etc/init.d/multipath-class-proxies '+remote_backup+'/class-proxies; '
            'cp /etc/config/multipath '+remote_backup+'/multipath'], check=True)
        subprocess.run(links.ssh+['tar -xf - -C /'], input=buffer.getvalue(), check=True)
        if pool:
            if a.ros_uid is not None or a.router_executable:
                raise ValueError('client ports do not enroll a local ROS executable')
            # Changing the approved pool is an administrator operation. Never
            # invalidate an active application's ownership journal in place.
            script='''set -e
! nft list table ip multipath_application >/dev/null 2>&1
! nft list table ip multipath_mptcp >/dev/null 2>&1
expected="$(uci -q get multipath.application.destination) $(uci -q get multipath.application.tun) $(uci -q get multipath.application.input_interface) $(uci -q get multipath.application.route_table) $(uci -q get multipath.application.rule_priority) $(uci -q get multipath.application.ports)"
owner=/var/run/multipath-application/owner
[ ! -f "$owner" ] || [ "$(cat "$owner")" = "$expected" ]
uci set 'multipath.application.ports='''+' '.join(str(port) for port in pool)+''''
uci commit multipath
rm -f "$owner"
'''
            subprocess.run(links.ssh+['sh -s'], input=script, text=True, check=True)
            backend['omr_shared'].update(ports=pool, port_management=True)
        subprocess.run(links.ssh+['uci set multipath.protocol_control=protocol_control && '
            'uci set multipath.protocol_control.enabled=1 && uci commit multipath'], check=True)
        backend['omr_shared']['protocol_control'] = dict(
            peer_profile=str(a.peer_profile.resolve()), peer_status=peer['runtime_status'])
        write(a.backend_profile, backend)
        for path in (ROOT/'control/multipath').glob('*.py'):
            target = a.backend_package/path.name
            save(target); shutil.copyfile(path, target); target.chmod(0o644)
        subprocess.run(['systemctl', 'restart', a.backend_unit], check=True)
    else:
        raise ValueError('invalid peer role')
    print('Common protocol control enrolled. ROS applications were not restarted. Private backups:', backup)


if __name__ == '__main__':
    main()
