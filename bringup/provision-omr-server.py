#!/usr/bin/env python3
"""Provision the control-side OpenMPTCProuter Server from the node file.

Run once, as root, on the CONTROL PC (node.role = server):

  sudo ./multipath omr-server --peer-id ROBOT_PEER_ID

Everything is derived from the user's node.json5 and the private inputs below;
nothing in the ROS application changes.  Each step calls the existing,
individually reviewed installer, so a rerun keeps what is already installed.

Private inputs (root-owned, 0600), prepared once by the administrator:
  /etc/rmw-multipath/credentials/{ca.crt,server.crt,server.key,mpquic.psk}
      MQVPN TLS/PSK shared with the robot's OMR Router
  /etc/rmw-multipath/credentials/shadowsocks-base.json
      {"method": ..., "password": ...} shared with the robot's OMR Router
  /usr/local/libexec/rmw-multipath/mqvpn-runtime/launch   MQVPN 0.19.2 runtime
  /usr/local/libexec/rmw-multipath/ssserver               shadowsocks-rust server

Why OMR stays resident (not part of each ROS process): the MQVPN/MPTCP tunnel,
its path state and the root-only network changes must outlive ROS nodes, and
ROS nodes must not run with root privileges.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.config import find_config, load, peer_runtime  # noqa: E402

CREDENTIALS = Path('/etc/rmw-multipath/credentials')
RUNTIME = Path('/usr/local/libexec/rmw-multipath')
MACHINE = 'rmw-omr-server'
BRIDGE = 'br-rmw-omrs'
STATE = Path('/var/lib/multipath-peer-network')
PKI = Path('/var/lib/rmw-multipath-v3-pki/server')


def write(path, value, mode=0o600):
    """Write a root profile; return True when the content changed."""
    path = Path(path)
    text = value if isinstance(value, str) else json.dumps(value, indent=2) + '\n'
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + '.pending')
    old = os.umask(0o077)
    try:
        pending.write_text(text)
    finally:
        os.umask(old)
    pending.chmod(mode)
    pending.replace(path)
    return True


def run(*argv):
    print('+', ' '.join(str(a) for a in argv), flush=True)
    subprocess.run([str(a) for a in argv], check=True)


def step(script, profile):
    run(sys.executable, ROOT / 'bringup' / script, '--profile', profile)


def active(unit):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit]).returncode == 0


def normalized(value):
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, list):
        items = [normalized(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
    return value


def ensure(unit, script, profile, installed=None, restart_needed=False):
    """Install when the service is missing; never silently replace a reviewed profile.

    Reinstalling restarts the service, which would drop a live tunnel, so a
    running service with an equivalent installed profile is left alone.
    """
    if not active(unit):
        step(script, profile)
        return
    if installed and Path(installed).exists():
        same = normalized(json.loads(Path(installed).read_text())) == normalized(json.loads(Path(profile).read_text()))
        if not same:
            print(f'! {unit}: installed {installed} differs from {profile}; review it, then rerun '
                  f'{script} manually. Kept the running service.')
            return
    if restart_needed:
        step(script, profile)
    else:
        print(f'= {unit} already running with this profile')


def require(path):
    if not Path(path).exists():
        raise SystemExit(f'missing private input {path}; see the header of {Path(__file__).name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', help='node file (default: the ROS user\'s node.json5)')
    parser.add_argument('--peer-id', required=True,
                        help='certificate PeerID of the robot\'s OMR Router (its identity.json)')
    parser.add_argument('--peer-bootstrap', nargs='*', default=[], metavar='ADDRESS@INTERFACE',
                        help='robot data-NIC address reachable through a local data NIC')
    parser.add_argument('--uplink', help='Internet uplink for the container (default: first management NIC)')
    args = parser.parse_args()
    if os.geteuid():
        raise SystemExit('run with sudo')
    config = args.config
    if not config and (ROOT / 'config/node.json5').exists():
        config = str(ROOT / 'config/node.json5')
    if not config and os.environ.get('SUDO_UID'):
        home = Path(subprocess.check_output(['getent', 'passwd', os.environ['SUDO_UID']], text=True).split(':')[5])
        candidate = home / '.config/rmw_multipath/node.json5'
        config = str(candidate) if candidate.exists() else None
    data = load(find_config(config))
    if data['node']['role'] != 'server':
        raise SystemExit('the OMR Server belongs on the node with role "server" (the control PC)')
    if len(data['peers']) != 1:
        raise SystemExit('this provisioning step supports exactly one robot peer')
    peer = data['peers'][0]
    interfaces = data['omr']['interfaces']
    management = data['omr']['management_interfaces']
    if interfaces == 'auto' or management == 'auto':
        raise SystemExit('run `multipath init` first so the data NICs are explicit')
    uplink = args.uplink or (management[0] if management else None)
    if not uplink:
        raise SystemExit('give --uplink (the NIC with Internet access)')
    for name in ('ca.crt', 'server.crt', 'server.key', 'mpquic.psk', 'shadowsocks-base.json'):
        require(CREDENTIALS / name)
    require(RUNTIME / 'mqvpn-runtime/launch')
    require(RUNTIME / 'ssserver')

    host = ipaddress.ip_interface(data['omr'].get('application_address', '10.249.0.1') + '/24')
    container = ipaddress.ip_interface(f'{host.network.network_address + 2}/24')
    mpquic = peer_runtime(data, peer['id'], 'mpquic')
    classes = data['communication']['classes']
    ports = sorted({c['port'] for c in classes.values()})
    ports = sorted(set(ports) | set(range(min(ports), min(ports) + max(4, len(ports)))))

    # 1. Physical NIC link-local addressing (host).
    write('/etc/multipath/addressing.input.json', {
        'include': interfaces, 'exclude': [], 'management_interfaces': management, 'dhcp': False,
        'table_start': 60100, 'table_end': 60115, 'rule_priority_start': 16100,
        'allow_default_route_interfaces': []})
    ensure('multipath-addresses', 'install-addresses.py', '/etc/multipath/addressing.input.json',
           '/etc/multipath/addressing.json')

    # 2. OMR Server container (systemd-nspawn), created once from a minimal rootfs.
    base = Path('/var/lib/machines/omr-server-base')
    if not (Path('/var/lib/machines') / MACHINE).exists() and not (base / 'etc/os-release').exists():
        run('debootstrap', '--variant=minbase',
            '--include=systemd,systemd-sysv,dbus,iproute2,nftables,procps,ca-certificates,python3',
            'jammy', base, 'http://archive.ubuntu.com/ubuntu')
    container_profile = {'machine': MACHINE, 'source_machine': base.name, 'bridge': BRIDGE,
                         'host_address': str(host), 'container_address': str(container),
                         'uplink_interface': uplink}
    write('/etc/multipath/omr-server-container.json', container_profile)
    ensure(f'systemd-nspawn@{MACHINE}', 'provision-omr-server-container.py',
           '/etc/multipath/omr-server-container.json',
           f'/var/lib/machines/{MACHINE}/etc/rmw-multipath-omr-server.json')

    # 3. Physical endpoints inside the container (IPVLAN works for Wi-Fi too).
    write('/etc/multipath/server-l2.input.json', {
        'machine': MACHINE, 'unit': f'systemd-nspawn@{MACHINE}.service',
        'include': interfaces, 'exclude': management,
        'address_status': '/run/multipath-addresses/status.json',
        'state_directory': '/var/lib/multipath-server-l2',
        'runtime_status': '/run/multipath-server-l2/status.json',
        'autoip_hook': '/usr/local/lib/multipath-addresses/autoip-action.sh',
        'link_kind': 'ipvlan', 'stock_omr_reconciler': False})
    ensure('multipath-server-l2', 'install-server-l2.py', '/etc/multipath/server-l2.input.json',
           '/etc/multipath/server-l2.json')

    # 4. Shared MQVPN (MPQUIC) server: WLB + BBRv2, 500 ms / 8192-packet reorder.
    transports = data['omr']['transports']
    psk = (CREDENTIALS / 'mpquic.psk').read_text().strip()
    changed = write('/etc/multipath/mqvpn-server.conf', f"""[Interface]
Listen = 0.0.0.0:{mpquic['udp_port']}
Subnet = {mpquic['subnet']}
TunName = {mpquic['interface']}
MTU = 1350
LogLevel = warn
ManageRoutes = false
KillSwitch = false
[TLS]
Cert = {CREDENTIALS / 'server.crt'}
Key = {CREDENTIALS / 'server.key'}
[Auth]
Key = {psk}
MaxClients = 4
[Multipath]
Scheduler = {transports['mpquic']['scheduler']}
CC = {transports['mpquic']['congestion_control']}
AllowClientScheduler = true
[Advanced]
DscpPriority = true
UdpGso = false
[Hybrid]
Enabled = true
Tcp = stream
EgressAllow = {host.ip}/32
[Control]
Listen = 127.0.0.1:9091
[Reorder]
Enabled = true
MaxWaitMs = 500
CapPackets = 8192
""")
    changed |= write('/etc/multipath/shared-server.input.json', {
        'l2_profile': '/etc/multipath/server-l2.json',
        'binary': str(RUNTIME / 'mqvpn-runtime/launch'),
        'configuration': '/etc/multipath/mqvpn-server.conf',
        'return_route': {'destination': mpquic['subnet'], 'gateway': str(container.ip), 'interface': BRIDGE},
        'protocol_overrides': str(STATE / 'protocol-overrides.json')})
    ensure('multipath-mqvpn-auto-server', 'install-omr-shared-server.py',
           '/etc/multipath/shared-server.input.json', '/etc/multipath/shared-server.json', changed)

    # 5. Shadowsocks server for MPTCP (default scheduler + CUBIC, host kernel).
    secret = json.loads((CREDENTIALS / 'shadowsocks-base.json').read_text())
    changed = write('/etc/multipath/ss-server-config.json', {
        'server': '0.0.0.0', 'server_port': 65281, 'method': secret['method'],
        'password': secret['password'], 'timeout': secret.get('timeout', 300), 'no_delay': True,
        'mode': 'tcp_only', 'mptcp': True})
    changed |= write('/etc/multipath/ss-server.input.json', {
        'l2_profile': '/etc/multipath/server-l2.json', 'binary': str(RUNTIME / 'ssserver'),
        'configuration': '/etc/multipath/ss-server-config.json'})
    ensure('multipath-ss-auto-server', 'install-omr-ss-server.py', '/etc/multipath/ss-server.input.json',
           '/etc/multipath/ss-server.json', changed)

    # 6. Authenticated (mTLS) peer discovery and path admission.
    if not (PKI / 'identity.json').exists():
        run(sys.executable, ROOT / 'bringup/issue-peer-identity.py', '--authority', '/var/lib/multipath/pki',
            '--output', PKI, '--uid', 0, '--gid', 0)
        for name in ('ca.crt', 'peer.crt', 'peer.key', 'identity.json'):
            (PKI / name).chmod(0o600)
    bootstrap = []
    for item in args.peer_bootstrap:
        address, _, interface = item.partition('@')
        bootstrap.append({'address': address, 'port': 29991, 'peer_id': args.peer_id,
                          **({'interface': interface} if interface else {})})
    STATE.mkdir(mode=0o700, exist_ok=True)
    write('/etc/multipath/peer-network.input.json', {
        'role': 'server',
        'discovery': {'enabled': True, 'server_name': 'multipath.peer', 'scout_port': 29990,
                      'https_port': 29991, 'multicast': True, 'probe_timeout_seconds': 0.8,
                      'ca_file': str(PKI / 'ca.crt'), 'certificate_file': str(PKI / 'peer.crt'),
                      'private_key_file': str(PKI / 'peer.key'),
                      'approved_peer_ids': [args.peer_id], 'bootstrap': bootstrap},
        'state_directory': str(STATE), 'runtime_status': '/run/multipath-peer-network/status.json',
        'l2_profile': '/etc/multipath/server-l2.json', 'l2_status': '/run/multipath-server-l2/status.json',
        'udp_port': mpquic['udp_port'], 'apply_paths': True, 'vpn_control_port': 9091,
        'firewall_input': {'family': 'inet', 'table': 'rmw_omr', 'chain': 'input'},
        'firewall_forward': {'family': 'inet', 'table': 'rmw_omr', 'chain': 'forward',
                             'input_interface': mpquic['interface'], 'output_interface': 'host0',
                             'source_network': mpquic['subnet'], 'destination': str(host.ip),
                             'ports': ports},
        'mptcp': {'port': 65281, 'id_start': 232, 'id_end': 239},
        'transport_peer_id': args.peer_id, 'shadowsocks_dscp_reflection': True,
        'protocol_control': {'writers': [args.peer_id],
                             'shared_server_profile': '/etc/multipath/shared-server.json',
                             'shadowsocks_unit': 'multipath-ss-auto-server.service',
                             'override_file': str(STATE / 'protocol-overrides.json')}})
    ensure('multipath-peer-network', 'install-peer-network.py', '/etc/multipath/peer-network.input.json',
           '/etc/multipath/peer-network.json')

    # 7. Delegation read by `multipath enroll`.
    write('/etc/rmw-multipath/omr-delegation.json', {
        'schema_version': 1,
        'nodes': {data['node']['id']: {'role': 'server', 'peers': {peer['id']: {'omr_shared': {
            'l2_profile': '/etc/multipath/server-l2.json',
            'peer_status': '/run/multipath-peer-network/status.json',
            'destination': peer.get('application_address', '10.200.0.1'),
            'local_address': str(host.ip), 'ports': ports, 'uplink_interface': BRIDGE,
            'gateway': str(container.ip), 'route_table': 24720, 'rule_priority': 24721,
            'mptcp': True}}}}}})
    time.sleep(1)
    print(json.dumps({'omr_server': MACHINE, 'bridge': BRIDGE, 'application_address': str(host.ip),
                      'mpquic': mpquic, 'mptcp_port': 65281, 'peer_id': args.peer_id,
                      'control_peer_id': json.loads((PKI / 'identity.json').read_text())['peer_id'],
                      'next': 'sudo ./multipath enroll'}, indent=2))


if __name__ == '__main__':
    main()
