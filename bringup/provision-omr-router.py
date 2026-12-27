#!/usr/bin/env python3
"""Set up the robot-side OpenMPTCProuter Router from the node file.

  sudo ./multipath omr-router

Normally the control PC's `sudo ./multipath omr` runs this on every robot over
SSH, right after it delivered the robot's enrollment bundle; running it by
hand on the robot does the same.  Nothing is passed on the command line:

  node.json5           NICs, the control PC, classes and transports
  enrollment bundle    ~/.cache/rmw_multipath/omr-bundle.tar of the user who
                       runs sudo, written by the control PC: this robot's
                       certificate (issued by the control PC's CA), the
                       shared MQVPN/Shadowsocks credentials and the MQVPN
                       runtime.  It is imported once and then deleted.

Steps (each calls the existing, individually reviewed installer):
  1. link-local addressing of the data NICs (host);
  2. the OMR appliance: the pinned OpenMPTCProuter image is downloaded and
     checked, a private overlay is seeded with its LAN address and this PC's
     own SSH key, and it runs under QEMU (rmw-multipath-omr-router.service);
  3. the data NICs are attached to the appliance (macvtap, no host change);
  4. authenticated (mTLS) discovery of the control PC on every path;
  5. the MQVPN client and the MPTCP proxies inside the appliance;
  6. the delegation for `multipath enroll`, the enrollment and a Router restart.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.config import (ConfigError, ROUTER_APPLICATION_ADDRESS, SERVER_APPLICATION_ADDRESS,
                              find_config, load, peer_runtime)  # noqa: E402
from multipath import provision as p  # noqa: E402

PKI = Path('/var/lib/rmw-multipath-v3-pki/router')
VM_STATE = Path('/var/lib/rmw-multipath-omr-router')
VM_UNIT = 'rmw-multipath-omr-router.service'
SEED = Path('/var/lib/rmw-multipath-omr-router-seed')
LINKS_STATE = Path('/var/lib/rmw-multipath-omr-links')
SSH_KEY = LINKS_STATE / 'identity'
AUTOIP = Path('/usr/local/libexec/rmw-multipath/autoip-runtime')
KNOWN_HOSTS = LINKS_STATE / 'known_hosts'
GUEST = '10.200.0.2'
BUNDLE_NAME = '.cache/rmw_multipath/omr-bundle.tar'
BUNDLE_FILES = {'bundle.json', 'pki/ca.crt', 'pki/peer.crt', 'pki/peer.key', 'pki/identity.json',
                'credentials/ca.crt', 'credentials/mpquic.psk', 'credentials/shadowsocks-base.json'}
FIRST_BOOT = f"""#!/bin/sh
# rmw_multipath: the appliance's private LAN towards this PC only.  The data
# NICs are attached later by multipath-omr-links; nothing else is changed.
uci -q delete network.lan.type
uci set network.lan.device='eth0'
uci set network.lan.proto='static'
uci set network.lan.ipaddr='{GUEST}'
uci set network.lan.netmask='255.255.255.0'
uci set network.lan.ipv6='0'
uci -q delete network.lan.ip6assign
uci set openmptcprouter.settings.vpn='none'
uci commit network
uci commit openmptcprouter
chmod 0600 /etc/dropbear/authorized_keys
exit 0
"""


def log(message):
    print(f'== {message}', flush=True)


def import_bundle(data):
    """Install the bundle the control PC delivered; return True if one was found."""
    user = p.invoking_user()
    bundle = Path(user.pw_dir) / BUNDLE_NAME
    if not bundle.exists():
        return False
    info = bundle.stat()
    if info.st_uid != user.pw_uid or info.st_mode & 0o077:
        raise SystemExit(f'{bundle} must belong to {user.pw_name} and be private (0600)')
    control = data['peers'][0]['id']
    digest = p.file_sha256(bundle)
    marker = Path('/etc/rmw-multipath/control-peer.json')
    if (marker.exists() and json.loads(marker.read_text()).get('bundle_sha256') == digest
            and (PKI / 'identity.json').exists()):
        bundle.unlink()
        print('= enrollment bundle unchanged')
        return False
    with tempfile.TemporaryDirectory(prefix='rmw-omr-bundle-') as temporary:
        work = Path(temporary)
        with tarfile.open(bundle) as tar:
            for member in tar.getmembers():
                name = member.name
                allowed = name in BUNDLE_FILES or name.startswith('mqvpn-runtime/') or name in (
                    'pki', 'credentials', 'mqvpn-runtime')
                if not allowed or '..' in Path(name).parts or not (member.isfile() or member.isdir()):
                    raise SystemExit(f'unexpected entry {name!r} in the enrollment bundle')
            tar.extractall(work)
        meta = json.loads((work / 'bundle.json').read_text())
        if meta.get('robot_id') != data['node']['id'] or meta.get('control_id') != control:
            raise SystemExit(f'the enrollment bundle is for {meta.get("robot_id")} paired with '
                             f'{meta.get("control_id")}, not for {data["node"]["id"]} paired with {control}')
        missing = [n for n in BUNDLE_FILES if not (work / n).is_file()]
        if missing or not (work / 'mqvpn-runtime/launch').is_file():
            raise SystemExit('the enrollment bundle is incomplete: ' + ', '.join(missing or ['mqvpn-runtime']))
        for source, target in (('pki', PKI), ('credentials', p.CREDENTIALS),
                               ('mqvpn-runtime', p.RUNTIME / 'mqvpn-runtime')):
            if target.exists():
                shutil.rmtree(target)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            shutil.copytree(work / source, target)
            p.protect_tree(target)
        p.write(marker, {'control_id': control, 'control_peer_id': meta['control_peer_id'],
                         'robot_peer_id': meta['robot_peer_id'], 'bundle_sha256': digest})
    bundle.unlink()
    log(f'imported this robot\'s certificate ({meta["robot_peer_id"]}) from {control}')
    return True


def vm_profile(image, user):
    return {'unit': VM_UNIT, 'user': user.pw_name, 'base_image': str(image),
            'base_sha256': p.OMR_IMAGE['sha256'], 'state_directory': str(VM_STATE),
            'bridge': 'br-rmw-omrr', 'tap': 'tap-rmw-omrr', 'host_address': '10.200.0.1/24',
            'guest_address': GUEST, 'lan_mac': '52:54:00:20:00:01', 'memory_mb': 768, 'cpus': 2,
            'seed': str(SEED)}


def prepare_seed():
    """This PC's own SSH key for the appliance, and its first-boot LAN settings."""
    LINKS_STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not SSH_KEY.exists():
        p.run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'rmw-multipath-omr-links',
              '-f', SSH_KEY)
    public = SSH_KEY.with_name(SSH_KEY.name + '.pub')
    if not public.exists():
        public.write_text(subprocess.run(['ssh-keygen', '-y', '-f', str(SSH_KEY)], check=True,
                                         capture_output=True, text=True).stdout)
    if SEED.exists():
        shutil.rmtree(SEED)
    (SEED / 'etc/dropbear').mkdir(parents=True, mode=0o755)
    (SEED / 'etc/uci-defaults').mkdir(parents=True, mode=0o755)
    for directory in (SEED, SEED / 'etc'):
        directory.chmod(0o755)
    shutil.copyfile(public, SEED / 'etc/dropbear/authorized_keys')
    (SEED / 'etc/dropbear/authorized_keys').chmod(0o600)
    (SEED / 'etc/uci-defaults/99-rmw-multipath').write_text(FIRST_BOOT)
    (SEED / 'etc/uci-defaults/99-rmw-multipath').chmod(0o755)


def ensure_vm(image, user):
    """Run the appliance; rebuild it when it was made from another image or profile."""
    profile = vm_profile(image, user)
    owner = VM_STATE / 'profile.json'
    if owner.exists() and json.loads(owner.read_text()) != profile:
        log('the OMR appliance was made from another image or profile; rebuilding it '
            '(its contents are derived from node.json5 and are recreated below)')
        subprocess.run(['systemctl', 'disable', '--now', VM_UNIT], check=False)
        shutil.rmtree(VM_STATE)
        KNOWN_HOSTS.unlink(missing_ok=True)
        Path('/etc/systemd/system', VM_UNIT).unlink(missing_ok=True)
    if owner.exists() and p.active(VM_UNIT):
        print(f'= {VM_UNIT} already running with this image')
        return False
    prepare_seed()
    p.write('/etc/multipath/router-vm.json', profile)
    p.step('provision-omr-router-vm.py', '/etc/multipath/router-vm.json')
    return True


def ensure_autoip():
    """Link-local addressing inside the appliance uses this PC's avahi-autoipd,
    packaged with its own glibc loader (the appliance itself is musl)."""
    program = shutil.which('avahi-autoipd')
    if not program:
        raise SystemExit('missing avahi-autoipd: sudo apt install avahi-autoipd')
    manifest = AUTOIP / 'RUNTIME.json'
    if manifest.exists() and json.loads(manifest.read_text())['program_sha256'] == p.file_sha256(program):
        return False
    if AUTOIP.exists():
        shutil.rmtree(AUTOIP)
    AUTOIP.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    p.run(sys.executable, ROOT / 'bringup/package-private-runtime.py', '--program', program,
          '--output', AUTOIP, stdout=subprocess.DEVNULL)
    return True


def wait_for_appliance(new):
    """Wait until the appliance answers SSH; pin its host key on first contact.

    The appliance is reachable only on this PC's private bridge, so the key
    it presents at its first boot is the one recorded."""
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=3', '-o', 'IdentitiesOnly=yes',
               '-i', str(SSH_KEY), '-o', f'UserKnownHostsFile={KNOWN_HOSTS}']
    if new or not KNOWN_HOSTS.exists():
        KNOWN_HOSTS.unlink(missing_ok=True)
        command += ['-o', 'StrictHostKeyChecking=accept-new']
    else:
        command += ['-o', 'StrictHostKeyChecking=yes']
    log('waiting for the OMR appliance to boot')
    deadline = time.time() + 240
    while time.time() < deadline:
        if subprocess.run(command + [f'root@{GUEST}', 'true'], capture_output=True).returncode == 0:
            KNOWN_HOSTS.chmod(0o600)
            return
        time.sleep(3)
    raise SystemExit(f'the OMR appliance did not answer SSH; see {VM_STATE}/console.log')


def wait_for_links(interfaces, since):
    """Wait for a status the (possibly just restarted) reconciler wrote after `since`."""
    status = Path('/run/multipath-omr-links/status.json')
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            if status.stat().st_mtime < since:
                raise ValueError('status from before the restart')
            value = json.loads(status.read_text())
            ready = {r['interface'] for r in value.get('links', [])
                     if r.get('guest_carrier') and r.get('carrier') and r.get('guest_interface')}
            if value.get('state') == 'L2_READY' and ready:
                missing = sorted(set(interfaces) - ready)
                if missing:
                    print('note: no carrier yet on ' + ', '.join(missing) + ' (used once it comes up)')
                return
        except (OSError, ValueError):
            pass
        time.sleep(2)
    raise SystemExit('the data NICs were not attached to the OMR appliance; '
                     'check `systemctl status multipath-omr-links` and the cables')


def bootstrap_rows(data, control_peer_id, interfaces):
    """Control PC addresses from node.json5 that a local data NIC can reach directly."""
    listing = json.loads(subprocess.run(['ip', '-j', 'address', 'show'], capture_output=True,
                                        text=True, check=True).stdout)
    networks = [(row['ifname'], ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network)
                for row in listing if row.get('ifname') in interfaces
                for a in row.get('addr_info', []) if a.get('family') == 'inet']
    rows = []
    for address in data['peers'][0]['addresses']:
        ip = ipaddress.ip_address(address)
        if ip.is_link_local or ip.version != 4:
            continue
        for name, network in networks:
            if ip in network and not network.network_address.is_link_local:
                rows.append({'address': address, 'port': p.PEER_HTTPS_PORT,
                             'peer_id': control_peer_id, 'interface': name})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     prog='multipath omr-router')
    parser.add_argument('--yes', action='store_true',
                        help='stop services left by an earlier role of this PC without asking')
    arguments = parser.parse_args()
    if os.geteuid():
        raise SystemExit('run with sudo: sudo ./multipath omr-router')
    p.exclusive()
    p.ensure_build()
    path = find_config(None)
    if path is None:
        raise SystemExit('no node configuration; run `./multipath setup` and `./multipath pair add` first')
    try:
        data = load(path)
    except ConfigError as error:
        raise SystemExit(f'{path}: {error}')
    if data['node']['role'] != 'router':
        raise SystemExit('the OMR Router belongs on the robot PC (node.role "router"); '
                         'on the control PC run `sudo ./multipath omr`')
    if len(data['peers']) != 1:
        raise SystemExit('this robot has no control PC yet: paste its line (./multipath pair code) on the '
                         'control PC and run `sudo ./multipath omr` there')
    management = data['omr']['management_interfaces']
    if management == 'auto' or not management:
        raise SystemExit('node.json5 needs omr.management_interfaces (the NIC for SSH and Internet); '
                         'rerun `./multipath setup`')
    # The OMR VM bridges wired NICs only; "auto" also takes NICs plugged in later.
    patterns, interfaces = p.data_interfaces(data['omr'], wired_only=True)
    p.retire_leftovers(data, arguments.yes)
    p.ensure_packages('router')
    p.ensure_data_nics(interfaces)
    peer = data['peers'][0]
    if 'mpquic' not in peer['transports']:
        raise SystemExit('the OMR Router carries the control PC over MQVPN; keep mpquic in peers[].transports')

    imported = import_bundle(data)
    marker = Path('/etc/rmw-multipath/control-peer.json')
    if not marker.exists() or not (PKI / 'identity.json').exists():
        raise SystemExit('this robot has no certificate yet.  On the control PC run:\n'
                         '  sudo ./multipath omr\n'
                         'which delivers it over SSH and then runs this command here.')
    enrolled = json.loads(marker.read_text())
    if enrolled['control_id'] != peer['id']:
        raise SystemExit(f'this robot was enrolled by {enrolled["control_id"]}, but node.json5 pairs it '
                         f'with {peer["id"]}; run `sudo ./multipath omr` on {peer["id"]}')
    control_peer_id = enrolled['control_peer_id']
    user = p.invoking_user()
    runtime = peer_runtime(data, peer['id'], 'mpquic')
    ports = p.application_ports(data)
    control_app = peer.get('application_address', SERVER_APPLICATION_ADDRESS)
    own_app = data['omr'].get('application_address', ROUTER_APPLICATION_ADDRESS)

    log('1/6 link-local addressing of the data NICs')
    p.write('/etc/multipath/addressing.input.json', {
        'include': patterns, 'exclude': [], 'management_interfaces': management, 'dhcp': False,
        'table_start': 60100, 'table_end': 60115, 'rule_priority_start': 16100,
        'allow_default_route_interfaces': [], 'networkmanager_autoconnect': True,
        # The OMR VM bridges wired NICs only: the robot's Wi-Fi is never a data
        # NIC here (no link-local address, its profile is left alone).
        'data_never_default': True, 'wired_only': True})
    p.ensure('multipath-addresses', 'install-addresses.py', '/etc/multipath/addressing.input.json',
             '/etc/multipath/addressing.json')

    log('2/6 the OMR appliance (OpenMPTCProuter ' + p.OMR_IMAGE['file'].split('-r0')[0] + ')')
    image = p.fetch(p.OMR_IMAGE['url'], p.CACHE / p.OMR_IMAGE['file'], p.OMR_IMAGE['sha256'])
    new_vm = ensure_vm(image, user)
    wait_for_appliance(new_vm)

    log('3/6 attaching the data NICs to the appliance')
    p.write('/etc/multipath/omr-links.input.json', {
        'include': patterns, 'exclude': management, 'qemu_unit': VM_UNIT,
        'qemu_uid': user.pw_uid, 'qemu_executable': '/usr/bin/qemu-system-x86_64',
        'qemu_monitor': str(VM_STATE / 'monitor.sock'),
        'address_status': '/run/multipath-addresses/status.json',
        'ssh': {'host': GUEST, 'user': 'root', 'identity_file': str(SSH_KEY),
                'known_hosts_file': str(KNOWN_HOSTS)},
        'state_directory': '/var/lib/multipath-omr-links',
        'runtime_status': '/run/multipath-omr-links/status.json'})
    autoip_changed = ensure_autoip()
    links_since = time.time()
    p.ensure('multipath-omr-links', 'install-omr-links.py', '/etc/multipath/omr-links.input.json',
             '/etc/multipath/omr-links.json', restart_needed=new_vm or autoip_changed,
             extra=('--autoip-runtime', AUTOIP))
    wait_for_links(interfaces, links_since)

    log('4/6 authenticated discovery of ' + peer['id'])
    p.write('/etc/multipath/peer-network.input.json', {
        'role': 'client',
        'discovery': {'enabled': True, 'server_name': 'multipath.peer', 'scout_port': 29990,
                      'https_port': p.PEER_HTTPS_PORT, 'multicast': True, 'probe_timeout_seconds': 0.8,
                      'ca_file': str(PKI / 'ca.crt'), 'certificate_file': str(PKI / 'peer.crt'),
                      'private_key_file': str(PKI / 'peer.key'),
                      'approved_peer_ids': [control_peer_id],
                      'bootstrap': bootstrap_rows(data, control_peer_id, interfaces)},
        'state_directory': '/var/lib/multipath-peer-network',
        'runtime_status': '/run/multipath-peer-network/status.json',
        'l2_profile': '/etc/multipath/omr-links.json', 'l2_status': '/run/multipath-omr-links/status.json',
        'udp_port': runtime['udp_port'], 'apply_paths': True, 'transport_peer_id': control_peer_id,
        'mptcp': {'port': p.MPTCP_PORT, 'id_start': 232, 'id_end': 239}})
    p.ensure('multipath-peer-network', 'install-peer-network.py', '/etc/multipath/peer-network.input.json',
             '/etc/multipath/peer-network.json', restart_needed=new_vm or imported)

    log('5/6 MQVPN client and MPTCP proxies in the appliance')
    transports = data['omr']['transports']
    profile = {
        'l2_profile': '/etc/multipath/omr-links.json', 'mqvpn_runtime': str(p.RUNTIME / 'mqvpn-runtime'),
        'ca_file': str(p.CREDENTIALS / 'ca.crt'), 'psk_file': str(p.CREDENTIALS / 'mpquic.psk'),
        'server_name': 'rmw-multipath-' + peer['id'],
        # Placeholder only: the paths and the server's addresses on them come
        # from the authenticated discovery (mqvpn-paths.json in the appliance).
        'server_address': next((a for a in peer['addresses'] if ipaddress.ip_address(a).version == 4),
                               '169.254.0.1'),
        'udp_port': runtime['udp_port'], 'tun': runtime['interface'], 'subnet': runtime['subnet'],
        'control_port': 9091, 'scheduler': transports['mpquic']['scheduler'],
        'congestion_control': transports['mpquic']['congestion_control'],
        'application': {'destination': control_app, 'input_interface': 'eth0', 'ports': ports,
                        'route_table': 24700, 'rule_priority': 24701},
        'mptcp': {'base_configuration': '/etc/multipath/shadowsocks-auto.json',
                  'base_configuration_source': str(p.CREDENTIALS / 'shadowsocks-base.json'),
                  'server_port': p.MPTCP_PORT, 'local_port_start': 17500, 'local_port_end': 17563}}
    changed = p.write('/etc/multipath/omr-router-runtime.json', profile)
    stamp = Path('/var/lib/multipath-omr-links/router-runtime.sha256')
    digest = p.file_sha256('/etc/multipath/omr-router-runtime.json') + p.file_sha256(
        p.RUNTIME / 'mqvpn-runtime/RUNTIME.json') + p.file_sha256(p.CREDENTIALS / 'mpquic.psk') + p.code_digest()
    if changed or new_vm or imported or not stamp.exists() or stamp.read_text() != digest:
        p.step('install-omr-router-runtime.py', '/etc/multipath/omr-router-runtime.json')
        p.write(stamp, digest)
    else:
        print('= MQVPN client already installed with this profile')

    log('6/6 enrollment of the ROS network service')
    p.write(p.DELEGATION, {'schema_version': 1, 'nodes': {data['node']['id']: {
        'role': 'router', 'peers': {peer['id']: {'omr_shared': {
            'l2_profile': '/etc/multipath/omr-links.json',
            'peer_status': '/run/multipath-peer-network/status.json',
            'destination': control_app, 'local_address': own_app, 'ports': ports,
            'uplink_interface': 'br-rmw-omrr', 'gateway': GUEST,
            'route_table': 24720, 'rule_priority': 24721,
            'mptcp': 'mptcp' in peer['transports'],
            'protocol_control': {'peer_profile': '/etc/multipath/peer-network.json',
                                 'peer_status': '/run/multipath-peer-network/status.json'}}}}}}})
    p.enroll(str(path))
    p.record_apply(path, 'applied')
    p.install_config_watch(path, 'router')
    print(json.dumps({'omr_router': VM_UNIT, 'control': peer['id'], 'mpquic': runtime,
                      'next': 'on the control PC: ./multipath status'}, indent=2))


if __name__ == '__main__':
    main()
