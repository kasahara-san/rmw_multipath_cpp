#!/usr/bin/env python3
"""Install authenticated pre-VPN discovery as a root-owned singleton."""
import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    p = argparse.ArgumentParser(); p.add_argument('--profile', required=True, type=Path)
    args = p.parse_args()
    if os.geteuid():
        raise PermissionError('peer network enrollment requires root')
    sys.path.insert(0, str(ROOT/'control'))
    from multipath.omr_links import root_file
    from multipath.peer_network import PeerNetwork
    root_file(args.profile, True)
    settings = json.loads(args.profile.read_text())
    worker = PeerNetwork(args.profile); worker.close()
    if settings['role'] == 'client':
        # The client side is the OMR Router.  Install the small fail-closed
        # admission helper together with the host singleton so a fresh OMR
        # image cannot start discovery successfully but fail on first path
        # application.  The helper accepts only the two root-enrolled ports
        # and L2 resources already owned by multipath-omr-links.
        from multipath.omr_links import Links
        links = Links(settings['l2_profile'])
        data = (ROOT/'bringup/omr-peer-paths').read_bytes()
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w') as tar:
            entry = tarfile.TarInfo('usr/libexec/rmw-multipath/peer-paths')
            entry.size = len(data); entry.mode = 0o755
            tar.addfile(entry, io.BytesIO(data))
        subprocess.run(links.ssh+['tar -xf - -C /'], input=archive.getvalue(), check=True)
        tcp = settings.get('mptcp', {}).get('port')
        script = '''set -e
[ -f /etc/config/multipath ] || (umask 077; : > /etc/config/multipath)
uci set multipath.peer_admission=peer_admission
uci set multipath.peer_admission.udp_port="$1"
if [ -n "$2" ]; then
  uci set multipath.peer_admission.tcp_port="$2"
else
  uci -q delete multipath.peer_admission.tcp_port || true
fi
uci commit multipath
'''
        subprocess.run(links.ssh+['sh -s -- '+str(settings['udp_port'])+' '+
            (str(tcp) if tcp else "''")], input=script, text=True, check=True)
    if settings['role']=='server' and settings.get('mptcp'):
        l2_settings = json.loads(root_file(settings['l2_profile'], True).read_text())
        if l2_settings.get('stock_omr_reconciler', True):
            subprocess.run([sys.executable,str(ROOT/'bringup/guard-omr-mptcp.py'),
                            '--l2-profile',settings['l2_profile']],check=True)
    package = Path('/usr/local/lib/multipath-peer-network')
    package.mkdir(exist_ok=True); root_file(package); package.chmod(0o755)
    for name in ('__init__.py', 'peer_network.py', 'peer_discovery.py', 'managed_endpoints.py',
                 'omr_links.py', 'omr_l2.py', 'server_l2.py', 'telemetry.py', 'mptcp_paths.py', 'flow_qos.py', 'protocol_control.py', 'port_control.py', 'routed_ingress.py'):
        shutil.copyfile(ROOT/'control/multipath'/name, package/name); (package/name).chmod(0o644)
    # The Zenoh programs that discovery runs (scout and scout responder), with
    # the private libzenohc.so they load through RPATH $ORIGIN/.. .
    built = ROOT/'install/rmw_multipath_cpp/lib'
    programs = package/'bin'; programs.mkdir(exist_ok=True); programs.chmod(0o755)
    for source, target in ((built/'rmw_multipath_cpp/multipath_scout', programs/'multipath_scout'),
                           (built/'rmw_multipath_cpp/rmw_zenohd_core', programs/'rmw_zenohd_core'),
                           (built/'libzenohc.so', package/'libzenohc.so')):
        if not source.is_file():
            raise FileNotFoundError(f'{source} is missing; run ./multipath install first')
        temporary = target.with_name(target.name+'.new')
        shutil.copyfile(source, temporary); temporary.chmod(0o755); os.replace(temporary, target)
    # rmw_zenohd_core looks up its share/ directory through the ament index
    # even when given a configuration file, so the package directory is also
    # a minimal ament prefix (AMENT_PREFIX_PATH is set by peer_discovery).
    share = package/'share'
    shutil.rmtree(share, ignore_errors=True)
    shutil.copytree(ROOT/'install/rmw_multipath_cpp/share/rmw_multipath_cpp/config',
                    share/'rmw_multipath_cpp/config')
    marker = share/'ament_index/resource_index/packages/rmw_multipath_cpp'
    marker.parent.mkdir(parents=True); marker.write_text('')
    for path in [share, *share.rglob('*')]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    profile = Path('/etc/multipath/peer-network.json'); profile.parent.mkdir(exist_ok=True)
    if profile.exists() and json.loads(profile.read_text()) != settings:
        raise FileExistsError('review the installed peer enrollment before changing it')
    profile.write_text(json.dumps(settings, indent=2)+'\n'); profile.chmod(0o600)
    launcher = Path('/usr/local/libexec/multipath-peer-network')
    launcher.write_text('''#!/usr/bin/python3
import argparse,importlib.util,sys
spec=importlib.util.spec_from_file_location('multipath','/usr/local/lib/multipath-peer-network/__init__.py',submodule_search_locations=['/usr/local/lib/multipath-peer-network'])
module=importlib.util.module_from_spec(spec);sys.modules['multipath']=module;spec.loader.exec_module(module)
from multipath.peer_network import main
p=argparse.ArgumentParser();p.add_argument('--profile',required=True);main(p.parse_args().profile)
'''); launcher.chmod(0o755)
    unit = Path('/etc/systemd/system/multipath-peer-network.service')
    unit.write_text('''[Unit]
Description=Multipath authenticated physical peer discovery and path admission
After=multipath-addresses.service multipath-omr-links.service multipath-server-l2.service
Wants=multipath-addresses.service
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/bin/bash -c 'source /opt/ros/humble/setup.bash; exec /usr/bin/python3 -I /usr/local/libexec/multipath-peer-network --profile /etc/multipath/peer-network.json'
Restart=on-failure
RestartSec=3
RuntimeDirectory=multipath-peer-network
RuntimeDirectoryMode=0755
StateDirectory=multipath-peer-network
StateDirectoryMode=0700
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/run/multipath-peer-network /var/lib/multipath-peer-network
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
[Install]
WantedBy=multi-user.target
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', unit.name], check=True)
    print('Enabled authenticated physical peer singleton; no ROS application was restarted.')


if __name__ == '__main__':
    main()
