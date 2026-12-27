#!/usr/bin/env python3
"""Set up OpenMPTCProuter for the control PC and every paired robot.

  sudo ./multipath omr

Run on the CONTROL PC (node.role = server) after `multipath pair`.  Nothing is
passed on the command line; everything comes from node.json5:

  1. private inputs, made once and kept: the MQVPN TLS/PSK and Shadowsocks
     credentials (/etc/rmw-multipath/credentials), the patched MQVPN runtime
     (built from pinned sources) and the pinned shadowsocks-rust server;
  2. one certificate per robot, issued by this PC's private CA, so no PeerID
     is ever copied by hand;
  3. the OMR Server: a systemd-nspawn container, the data NICs inside it, one
     MQVPN server per robot (UDP port, overlay subnet and TUN derived from the
     node pair, as the robot derives them), the shared MPTCP (Shadowsocks)
     server and the authenticated peer service, then `multipath enroll`;
  4. for each robot (peers[].ssh, written by `pair add`): its enrollment
     bundle is copied over SSH and `sudo ./multipath omr-router` runs there.

Rerun it after changing node.json5 (NICs, robots, classes): what still
matches keeps running; what changed is replaced and its service restarted.

Why OMR stays resident (not part of each ROS process): the MQVPN/MPTCP tunnel,
its path state and the root-only network changes must outlive ROS nodes, and
ROS nodes must not run with root privileges.
"""
import argparse
import datetime
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.config import (ConfigError, ROUTER_APPLICATION_ADDRESS, SERVER_APPLICATION_ADDRESS,
                              find_config, load, peer_runtime)  # noqa: E402
from multipath.onboarding import pairing_code  # noqa: E402
from multipath import provision as p  # noqa: E402
from multipath.provision import write, run, ensure  # noqa: E402

CREDENTIALS = Path('/etc/rmw-multipath/credentials')
RUNTIME = Path('/usr/local/libexec/rmw-multipath')
MACHINE = 'rmw-omr-server'
BRIDGE = 'br-rmw-omrs'
STATE = Path('/var/lib/multipath-peer-network')
ROBOTS = Path('/var/lib/multipath/robots')
CA = Path('/var/lib/multipath/pki')
MQVPN_UNIT = 'multipath-mqvpn-auto-server'
PKI = Path('/var/lib/rmw-multipath-v3-pki/server')


def user_config():
    """The ROS user's node.json5 (the repository's, else the legacy per-user one)."""
    path = find_config(None)
    if path is None and os.environ.get('SUDO_UID'):
        candidate = Path(p.invoking_user().pw_dir) / '.config/rmw_multipath/node.json5'
        path = candidate if candidate.exists() else None
    if path is None:
        raise SystemExit('no node configuration; run `./multipath setup` and `./multipath pair add` first')
    return Path(path)


def ensure_runtimes():
    """The patched MQVPN runtime and the shadowsocks-rust server, built/fetched once.

    The MQVPN source key covers the pinned revisions in the build script and
    every patch, so a changed patch set is rebuilt (in its own directory)."""
    changed = False
    script = ROOT / 'bringup/build-mqvpn-private.py'
    parts = [script.read_bytes()] + [(ROOT / 'patches' / n).read_bytes() for n in sorted(
        x.name for x in (ROOT / 'patches').glob('*.patch') if x.name.startswith(('mqvpn-', 'xquic-')))]
    key = p.hashlib.sha256(b''.join(p.hashlib.sha256(x).digest() for x in parts)).hexdigest()
    stamp = RUNTIME / 'mqvpn-runtime.source'
    if not (RUNTIME / 'mqvpn-runtime/launch').exists() or not stamp.exists() or stamp.read_text().strip() != key:
        print('== building the patched MQVPN runtime (first run: about 10 minutes)', flush=True)
        build = ROOT / '.deps' / f'mqvpn-private-{key[:12]}'
        jobs = str(max(1, min(16, os.cpu_count() or 2)))
        if p.as_user([sys.executable, script, '--directory', build, '--jobs', jobs]).returncode:
            raise SystemExit('the MQVPN build failed; install the build tools:\n'
                             '  sudo apt install build-essential cmake git libevent-dev perl')
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'mqvpn-runtime'
            run(sys.executable, ROOT / 'bringup/package-private-runtime.py',
                '--program', build / 'build-multipath/mqvpn', '--output', output, '--source', build)
            pending = RUNTIME / 'mqvpn-runtime.pending'
            if pending.exists():
                shutil.rmtree(pending)
            RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o755)
            shutil.copytree(output, pending)
        for item in [pending, *pending.rglob('*')]:
            os.chown(item, 0, 0)
        old = RUNTIME / 'mqvpn-runtime.previous'
        if old.exists():
            shutil.rmtree(old)
        if (RUNTIME / 'mqvpn-runtime').exists():
            (RUNTIME / 'mqvpn-runtime').replace(old)
        pending.replace(RUNTIME / 'mqvpn-runtime')
        write(stamp, key + '\n', 0o644)
        changed = True
    if not (RUNTIME / 'ssserver').exists():
        print('== fetching the pinned shadowsocks-rust server', flush=True)
        directory = p.CACHE / 'shadowsocks-rust'
        run(sys.executable, ROOT / 'bringup/fetch-shadowsocks-server.py', '--architecture', 'x86_64',
            '--output', directory)
        shutil.copyfile(directory / 'ssserver', RUNTIME / 'ssserver')
        (RUNTIME / 'ssserver').chmod(0o755)
        changed = True
    return changed


def ensure_credentials(control_id):
    """MQVPN TLS (a private CA and this PC's server certificate), the MQVPN PSK
    and the Shadowsocks secret: generated once, never printed.  Robots receive
    the CA certificate, the PSK and the Shadowsocks secret in their bundle."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    CREDENTIALS.mkdir(parents=True, exist_ok=True, mode=0o700)
    CREDENTIALS.chmod(0o700)
    name = 'rmw-multipath-' + control_id
    changed = False
    current = None
    if all((CREDENTIALS / f).exists() for f in ('ca.crt', 'server.crt', 'server.key')):
        current = x509.load_pem_x509_certificate((CREDENTIALS / 'server.crt').read_bytes())
    if current is None or current.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value != name:
        now = datetime.datetime.now(datetime.timezone.utc)
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'rmw-multipath-v3-ca')])
        ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
              .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - datetime.timedelta(minutes=5))
              .not_valid_after(now + datetime.timedelta(days=3650))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                             critical=True)
              .sign(ca_key, hashes.SHA256()))
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (x509.CertificateBuilder()
                       .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
                       .issuer_name(ca_name).public_key(key.public_key())
                       .serial_number(x509.random_serial_number())
                       .not_valid_before(now - datetime.timedelta(minutes=5))
                       .not_valid_after(now + datetime.timedelta(days=3650))
                       .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                       .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                       .sign(ca_key, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        write(CREDENTIALS / 'ca.crt', ca.public_bytes(pem).decode())
        write(CREDENTIALS / 'server.key', key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())
        write(CREDENTIALS / 'server.crt', certificate.public_bytes(pem).decode())
        print(f'== generated the MQVPN TLS certificate for {name}', flush=True)
        changed = True
    if not (CREDENTIALS / 'mpquic.psk').exists():
        write(CREDENTIALS / 'mpquic.psk', secrets.token_hex(32) + '\n')
        changed = True
    if not (CREDENTIALS / 'shadowsocks-base.json').exists():
        write(CREDENTIALS / 'shadowsocks-base.json', {
            'method': 'chacha20-ietf-poly1305', 'password': secrets.token_urlsafe(48),
            'timeout': 300, 'no_delay': True})
        changed = True
    return changed


def robot_identities(peers):
    """One persistent certificate PeerID per robot, issued by this PC's CA."""
    result = {}
    for peer in peers:
        directory = ROBOTS / peer['id']
        ROBOTS.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = subprocess.run([sys.executable, ROOT / 'bringup/issue-peer-identity.py', '--authority', CA,
                              '--output', directory, '--uid', '0', '--gid', '0'],
                             check=True, capture_output=True, text=True).stdout
        result[peer['id']] = json.loads(out)['peer_id']
    return result


def local_networks(interfaces):
    listing = json.loads(subprocess.run(['ip', '-j', 'address', 'show'], capture_output=True,
                                        text=True, check=True).stdout)
    return [(row['ifname'], ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network)
            for row in listing if row.get('ifname') in interfaces
            for a in row.get('addr_info', []) if a.get('family') == 'inet']


def bootstrap_entries(peers, identities, networks):
    """Robot addresses from node.json5 that a local data NIC reaches directly.

    Multicast discovery finds every robot anyway; these rows only speed it up
    and work where multicast is filtered.  Link-local addresses change, so
    they are left to discovery."""
    rows = []
    for peer in peers:
        for address in peer['addresses']:
            ip = ipaddress.ip_address(address)
            if ip.version != 4 or ip.is_link_local:
                continue
            for name, network in networks:
                if ip in network and not network.network_address.is_link_local:
                    rows.append({'address': address, 'port': p.PEER_HTTPS_PORT,
                                 'peer_id': identities[peer['id']], 'interface': name})
    return rows


def bundle(robot_id, control_id, robot_peer_id, control_peer_id):
    """The robot's enrollment bundle (deterministic tar: same content, same bytes)."""
    files = [('bundle.json', json.dumps({
        'schema_version': 1, 'robot_id': robot_id, 'control_id': control_id,
        'robot_peer_id': robot_peer_id, 'control_peer_id': control_peer_id}, indent=2).encode() + b'\n')]
    for name in ('ca.crt', 'peer.crt', 'peer.key', 'identity.json'):
        files.append(('pki/' + name, (ROBOTS / robot_id / name).read_bytes()))
    for name in ('ca.crt', 'mpquic.psk', 'shadowsocks-base.json'):
        files.append(('credentials/' + name, (CREDENTIALS / name).read_bytes()))
    runtime = RUNTIME / 'mqvpn-runtime'
    for path in sorted(runtime.rglob('*')):
        if path.is_file() and not path.is_symlink():
            files.append(('mqvpn-runtime/' + str(path.relative_to(runtime)), path.read_bytes(),
                          0o755 if os.access(path, os.X_OK) else 0o644))
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w', format=tarfile.PAX_FORMAT) as tar:
        for entry in files:
            name, content = entry[0], entry[1]
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(content), entry[2] if len(entry) > 2 else 0o600, 0
            tar.addfile(info, io.BytesIO(content))
    return data.getvalue()


def deliver(peer, payload, code, domain=None):
    """Copy the bundle to the robot, register this control PC there (CODE is its
    pairing code) and run `sudo ./multipath omr-router`.  DOMAIN, if given,
    becomes the robot's ROS_DOMAIN_ID (node.align_robot_domains).

    SSH runs as the user who ran sudo here, with their keys and known hosts;
    one connection is shared, so a password (if any) is asked once, and the
    robot's sudo password is asked on this terminal."""
    user = p.invoking_user()
    ssh = peer.get('ssh')
    target_dir = Path(user.pw_dir) / 'rmw-multipath-bundles'
    manual = target_dir / f'{peer["id"]}.tar'
    set_domain = '' if domain is None else f' --domain {domain}'
    def keep_for_manual_copy(reason):
        target_dir.mkdir(mode=0o700, exist_ok=True)
        os.chown(target_dir, user.pw_uid, user.pw_gid)
        manual.write_bytes(payload)
        manual.chmod(0o600)
        os.chown(manual, user.pw_uid, user.pw_gid)
        print(f'! {peer["id"]}: {reason}.\n'
              f'  Copy {manual} to the robot as ~/.cache/rmw_multipath/omr-bundle.tar (mode 0600),\n'
              f'  then run there:\n'
              f'    ./multipath pair join {code}{set_domain}\n'
              f'    sudo ./multipath omr-router')
        return False
    if not ssh:
        return keep_for_manual_copy('node.json5 has no peers[].ssh (pair again with a current code)')
    destination = f'{ssh["user"]}@{ssh["host"]}'
    control = tempfile.mkdtemp(prefix='rmw-ssh-')
    os.chown(control, user.pw_uid, user.pw_gid)
    options = ['-o', 'ControlMaster=auto', '-o', f'ControlPath={control}/%C', '-o', 'ControlPersist=120',
               '-o', 'ConnectTimeout=10']
    try:
        print(f'== {peer["id"]}: delivering its enrollment over SSH to {destination}', flush=True)
        copy = p.as_user(['ssh', *options, destination,
                          'umask 077 && mkdir -p ~/.cache/rmw_multipath && '
                          'cat > ~/.cache/rmw_multipath/omr-bundle.tar.part && '
                          'mv ~/.cache/rmw_multipath/omr-bundle.tar.part ~/.cache/rmw_multipath/omr-bundle.tar'],
                         input=payload)
        if copy.returncode:
            return keep_for_manual_copy(
                f'SSH to {destination} failed. Check that the robot is on and reachable at '
                f'{ssh["host"]}, that it runs an SSH server (`./multipath setup` on the robot '
                f'installs openssh-server), and that peers[].ssh in node.json5 names its user and '
                f'management address')
        repository = ssh.get('repository', '~/rmw_multipath_cpp')
        quoted = shlex.quote(repository)
        remote = (f'cd {quoted} 2>/dev/null || {{ echo "ERROR: no repository at {repository} on the robot;'
                  f' clone it there or fix peers[].ssh.repository on the control PC" >&2; exit 64; }}; '
                  f'./multipath pair join {shlex.quote(code)} --as {shlex.quote(peer["id"])}{set_domain} || {{ '
                  f'echo "ERROR: the robot was not registered (see above). If it printed only the usage text, its'
                  f' repository is older: run git pull and ./multipath setup there" >&2; exit 66; }}; '
                  f'sudo -v || {{ echo "ERROR: {ssh["user"]} cannot use sudo on the robot;'
                  f' add it to the sudo group (sudo usermod -aG sudo {ssh["user"]})" >&2; exit 65; }}; '
                  f'sudo ./multipath omr-router')
        print(f'== {peer["id"]}: registering this control PC and running `sudo ./multipath omr-router` there '
              f'(the robot may ask for its sudo password)', flush=True)
        result = p.as_user(['ssh', '-t', *options, destination, remote])
        if result.returncode:
            print(f'! {peer["id"]}: `sudo ./multipath omr-router` failed there (exit {result.returncode}); '
                  f'fix the reported problem and rerun `sudo ./multipath omr`')
            return False
        return True
    finally:
        p.as_user(['ssh', '-o', f'ControlPath={control}/%C', '-O', 'exit', destination],
                  capture_output=True)
        shutil.rmtree(control, ignore_errors=True)


def mqvpn_configuration(runtime, transports, psk, host, control_port):
    return f"""[Interface]
Listen = 0.0.0.0:{runtime['udp_port']}
Subnet = {runtime['subnet']}
TunName = {runtime['interface']}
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
LaneCongestionControl = true
StreamLingerScheduler = true
UdpGso = false
[Hybrid]
Enabled = true
Tcp = stream
EgressAllow = {host.ip}/32
[Control]
Listen = 127.0.0.1:{control_port}
[Reorder]
Enabled = true
MaxWaitMs = 500
CapPackets = 8192
"""


def retire_mqvpn_units(wanted):
    """Stop per-robot or single-robot MQVPN units that this run no longer wants."""
    listing = subprocess.run(['systemctl', 'list-unit-files', '--no-legend', '--plain',
                              MQVPN_UNIT + '*.service'], capture_output=True, text=True).stdout
    for line in listing.splitlines():
        unit = line.split()[0] if line.split() else ''
        if not re.fullmatch(re.escape(MQVPN_UNIT) + r'(-[a-z][a-z0-9_-]*)?\.service', unit) or unit in wanted:
            continue
        enabled = subprocess.run(['systemctl', 'is-enabled', '--quiet', unit]).returncode == 0
        if not enabled and not p.active(unit):
            continue
        print(f'~ stopping {unit} (no longer in this configuration)')
        subprocess.run(['systemctl', 'disable', '--now', unit], check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     prog='multipath omr')
    parser.add_argument('--local', action='store_true',
                        help='apply this PC only; do not contact the robots (used when node.json5 is saved)')
    parser.add_argument('--yes', action='store_true',
                        help='stop services left by an earlier role of this PC without asking')
    arguments = parser.parse_args()
    if os.geteuid():
        raise SystemExit('run with sudo: sudo ./multipath omr')
    p.exclusive()
    p.ensure_build()
    config = user_config()
    try:
        data = load(config)
    except ConfigError as error:
        raise SystemExit(f'{config}: {error}')
    if data['node']['role'] != 'server':
        raise SystemExit('`multipath omr` runs on the control PC (node.role "server"); '
                         'a robot is set up from there (or: sudo ./multipath omr-router)')
    peers = data['peers']
    if not peers:
        raise SystemExit('node.json5 lists no robot peers; run `./multipath pair add <robot code>` first')
    if len(peers) > 32:
        raise SystemExit('one control PC serves at most 32 robots')
    for peer in peers:
        if 'mpquic' not in peer['transports']:
            raise SystemExit(f'robot {peer["id"]} must enable mpquic: the OMR Server carries every robot over MQVPN')
    single = len(peers) == 1
    management = data['omr']['management_interfaces']
    if management == 'auto':
        raise SystemExit('node.json5 needs omr.management_interfaces; rerun `./multipath setup`')
    # IPVLAN in the server container also carries Wi-Fi data NICs.
    patterns, interfaces = p.data_interfaces(data['omr'])
    uplink = management[0] if management else None
    if not uplink:
        raise SystemExit('node.json5 omr.management_interfaces is empty: list the NIC with Internet access')
    p.retire_leftovers(data, arguments.yes)
    p.ensure_packages('server')
    p.ensure_data_nics(interfaces)

    print('== 1/4 private inputs (credentials, MQVPN runtime, Shadowsocks server)', flush=True)
    runtime_changed = ensure_runtimes()
    credentials_changed = ensure_credentials(data['node']['id'])
    print('== 2/4 robot certificates', flush=True)
    identities = robot_identities(peers)
    print('== 3/4 OMR Server', flush=True)

    host = ipaddress.ip_interface(data['omr'].get('application_address', SERVER_APPLICATION_ADDRESS) + '/24')
    container = ipaddress.ip_interface(f'{host.network.network_address + 2}/24')
    runtimes = {peer['id']: peer_runtime(data, peer['id'], 'mpquic') for peer in peers}
    classes = data['communication']['classes']
    ports = sorted({c['port'] for c in classes.values()})
    ports = sorted(set(ports) | set(range(min(ports), min(ports) + max(4, len(ports)))))

    # 1. Physical NIC link-local addressing (host).
    write('/etc/multipath/addressing.input.json', {
        'include': patterns, 'exclude': [], 'management_interfaces': management, 'dhcp': False,
        'table_start': 60100, 'table_end': 60115, 'rule_priority_start': 16100,
        'allow_default_route_interfaces': [], 'data_never_default': True})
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
    #    Shared by every robot: one data NIC can reach several robots.
    write('/etc/multipath/server-l2.input.json', {
        'machine': MACHINE, 'unit': f'systemd-nspawn@{MACHINE}.service',
        'include': patterns, 'exclude': management,
        'address_status': '/run/multipath-addresses/status.json',
        'state_directory': '/var/lib/multipath-server-l2',
        'runtime_status': '/run/multipath-server-l2/status.json',
        'autoip_hook': '/usr/local/lib/multipath-addresses/autoip-action.sh',
        'link_kind': 'ipvlan', 'stock_omr_reconciler': False})
    ensure('multipath-server-l2', 'install-server-l2.py', '/etc/multipath/server-l2.input.json',
           '/etc/multipath/server-l2.json')

    # 4. MQVPN (MPQUIC) servers: WLB + BBRv2, 500 ms / 8192-packet reorder.
    #    One per robot, so each robot's scheduler runs over its own paths.  A
    #    single robot keeps the original unit and file names (and loopback
    #    control port 9091); with several, each control port is that robot's
    #    UDP port number on loopback TCP, which the config already keeps unique.
    transports = data['omr']['transports']
    psk = (CREDENTIALS / 'mpquic.psk').read_text().strip()
    wanted_units = set()
    servers = {}
    for peer in peers:
        runtime = runtimes[peer['id']]
        suffix = '' if single else '-' + peer['id']
        control_port = 9091 if single else runtime['udp_port']
        configuration = f'/etc/multipath/mqvpn-server{suffix}.conf'
        changed = write(configuration, mqvpn_configuration(runtime, transports, psk, host, control_port))
        changed |= runtime_changed or credentials_changed
        overrides = STATE / f'protocol-overrides{suffix}.json'
        changed |= write(f'/etc/multipath/shared-server{suffix}.input.json', {
            'l2_profile': '/etc/multipath/server-l2.json',
            'binary': str(RUNTIME / 'mqvpn-runtime/launch'),
            'configuration': configuration,
            'return_route': {'destination': runtime['subnet'], 'gateway': str(container.ip), 'interface': BRIDGE},
            'protocol_overrides': str(overrides)})
        unit = MQVPN_UNIT + suffix
        wanted_units.add(unit + '.service')
        servers[peer['id']] = {'unit': unit, 'control_port': control_port, 'overrides': overrides,
                               'profile': f'/etc/multipath/shared-server{suffix}.json'}
        ensure(unit, 'install-omr-shared-server.py', f'/etc/multipath/shared-server{suffix}.input.json',
               servers[peer['id']]['profile'], changed,
               extra=() if single else ('--instance', peer['id']))
    retire_mqvpn_units(wanted_units)

    # 5. Shadowsocks server for MPTCP (default scheduler + CUBIC, host kernel).
    #    Shared: each robot opens its own MPTCP connections to the same port.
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

    # 6. Authenticated (mTLS) peer discovery and path admission for every robot.
    if not (PKI / 'identity.json').exists():
        run(sys.executable, ROOT / 'bringup/issue-peer-identity.py', '--authority', '/var/lib/multipath/pki',
            '--output', PKI, '--uid', 0, '--gid', 0)
        for name in ('ca.crt', 'peer.crt', 'peer.key', 'identity.json'):
            (PKI / name).chmod(0o600)
    STATE.mkdir(mode=0o700, exist_ok=True)
    forward = {'family': 'inet', 'table': 'rmw_omr', 'chain': 'forward', 'output_interface': 'host0',
               'destination': str(host.ip), 'ports': ports}
    profile = {
        'role': 'server',
        'discovery': {'enabled': True, 'server_name': 'multipath.peer', 'scout_port': 29990,
                      'https_port': 29991, 'multicast': True, 'probe_timeout_seconds': 0.8,
                      'ca_file': str(PKI / 'ca.crt'), 'certificate_file': str(PKI / 'peer.crt'),
                      'private_key_file': str(PKI / 'peer.key'),
                      'approved_peer_ids': sorted(identities.values()),
                      'bootstrap': bootstrap_entries(peers, identities, local_networks(interfaces))},
        'state_directory': str(STATE), 'runtime_status': '/run/multipath-peer-network/status.json',
        'l2_profile': '/etc/multipath/server-l2.json', 'l2_status': '/run/multipath-server-l2/status.json',
        'apply_paths': True,
        'firewall_input': {'family': 'inet', 'table': 'rmw_omr', 'chain': 'input'},
        'mptcp': {'port': 65281, 'id_start': 232, 'id_end': 239},
        'shadowsocks_dscp_reflection': True}
    if single:
        peer = peers[0]
        runtime = runtimes[peer['id']]
        identifier = identities[peer['id']]
        profile.update({
            'udp_port': runtime['udp_port'], 'vpn_control_port': 9091,
            'firewall_forward': dict(forward, input_interface=runtime['interface'],
                                     source_network=runtime['subnet']),
            'transport_peer_id': identifier,
            # Remote scheduler/CC changes stay single-robot: MPTCP settings are
            # namespace-wide and would otherwise change every robot's tunnel.
            'protocol_control': {'writers': [identifier],
                                 'shared_server_profile': servers[peer['id']]['profile'],
                                 'shadowsocks_unit': 'multipath-ss-auto-server.service',
                                 'override_file': str(servers[peer['id']]['overrides'])}})
    else:
        writers = sorted(identities.values())
        profile.update({
            # MPTCP sysctls are shared by every robot; the control PC sets them.
            'shared_mptcp_protocol': {k: transports['mptcp'][k] for k in ('scheduler', 'congestion_control')},
            # Each robot still selects the MPQUIC scheduler/CC of its own server.
            'protocol_control': {'writers': writers,
                                 'shadowsocks_unit': 'multipath-ss-auto-server.service',
                                 'instances': {identities[peer['id']]: {
                                     'shared_server_profile': servers[peer['id']]['profile'],
                                     'override_file': str(servers[peer['id']]['overrides']),
                                     'unit': servers[peer['id']]['unit'] + '.service'} for peer in peers}},
            'firewall_forward': forward,
            'transport_peers': {identities[peer['id']]: {
                'udp_port': runtimes[peer['id']]['udp_port'],
                'vpn_control_port': servers[peer['id']]['control_port'],
                'input_interface': runtimes[peer['id']]['interface'],
                'source_network': runtimes[peer['id']]['subnet']} for peer in peers}})
    write('/etc/multipath/peer-network.input.json', profile)
    ensure('multipath-peer-network', 'install-peer-network.py', '/etc/multipath/peer-network.input.json',
           '/etc/multipath/peer-network.json')

    # 7. Delegation read by `multipath enroll`: one backend per robot, each
    #    reading only its own robot's paths and MQVPN observation.
    delegated = {}
    for index, peer in enumerate(sorted(peers, key=lambda p: p['id'])):
        shared = {
            'l2_profile': '/etc/multipath/server-l2.json',
            'peer_status': '/run/multipath-peer-network/status.json',
            'destination': peer.get('application_address', ROUTER_APPLICATION_ADDRESS),
            'local_address': str(host.ip), 'ports': ports, 'uplink_interface': BRIDGE,
            'gateway': str(container.ip), 'route_table': 24720 + 2 * index,
            'rule_priority': 24721 + 2 * index, 'mptcp': True}
        if not single:
            shared['transport_peer_id'] = identities[peer['id']]
        delegated[peer['id']] = {'omr_shared': shared}
    write('/etc/rmw-multipath/omr-delegation.json', {
        'schema_version': 1,
        'nodes': {data['node']['id']: {'role': 'server', 'peers': delegated}}})
    p.enroll(str(config))

    control_peer_id = json.loads((PKI / 'identity.json').read_text())['peer_id']
    bundles = {peer['id']: bundle(peer['id'], data['node']['id'], identities[peer['id']], control_peer_id)
               for peer in peers}
    # What each robot last received, so that a saved node.json5 can tell
    # which robots (a new one, say) still need `sudo ./multipath omr`.
    delivered_file = STATE / 'delivered-bundles.json'
    try:
        delivered = json.loads(delivered_file.read_text())
    except (OSError, ValueError):
        delivered = {}
    digests = {robot: hashlib.sha256(payload).hexdigest() for robot, payload in bundles.items()}
    if arguments.local:
        print('== 4/4 robots (not contacted: node.json5 was saved)', flush=True)
        done = {robot: delivered.get(robot) == digests[robot] for robot in bundles}
        notes = [f'{robot}: its enrollment changed (a new robot?); run `sudo ./multipath omr` on this PC'
                 for robot, ok in done.items() if not ok]
    else:
        print('== 4/4 OMR Router on each robot', flush=True)
        code = pairing_code(str(config))
        domain = data['node']['ros_domain_id'] if data['node'].get('align_robot_domains') else None
        done = {peer['id']: deliver(peer, bundles[peer['id']], code, domain) for peer in peers}
        delivered.update({robot: digests[robot] for robot, ok in done.items() if ok})
        write(delivered_file, delivered)
        notes = [f'{robot}: not set up yet; see the messages above, then rerun `sudo ./multipath omr`'
                 for robot, ok in done.items() if not ok]
    for note in notes:
        print('! ' + note, flush=True)
    p.record_apply(config, 'applied', notes=notes)
    p.install_config_watch(config, 'server')
    print(json.dumps({'omr_server': MACHINE, 'application_address': str(host.ip),
                      'robots': {peer['id']: {'ready': done[peer['id']], 'peer_id': identities[peer['id']],
                                              'mqvpn_unit': servers[peer['id']]['unit'] + '.service',
                                              'mpquic_udp_port': runtimes[peer['id']]['udp_port']}
                                 for peer in peers},
                      'next': './multipath status' if all(done.values())
                      else 'finish the robots listed above, then: ./multipath status'}, indent=2))
    if not all(done.values()) and not arguments.local:
        raise SystemExit(1)

if __name__ == '__main__':
    main()
