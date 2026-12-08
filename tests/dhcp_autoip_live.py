#!/usr/bin/env python3
"""Private NetworkManager 1.36/DHCP lease renewal alongside real Avahi DAD.

The mount namespace hides host NM state and profiles; the private system D-Bus
never contacts the host NetworkManager. Test NICs and DHCP server are veths.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'control'))
from multipath.addressing import Addresses


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=8, check=True, **kwargs)


def main():
    p = argparse.ArgumentParser(); p.add_argument('--worker', action='store_true')
    p.add_argument('--output', required=True, type=Path); a = p.parse_args()
    if os.geteuid():
        raise PermissionError('isolated network integration test requires root')
    out = a.output.resolve(); out.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not a.worker:
        before = run(['ip', '-j', 'route', 'show', 'default']).stdout
        result = subprocess.run(['unshare', '--mount', '--propagation', 'private',
            sys.executable, str(Path(__file__).resolve()), '--worker', '--output', str(out)])
        assert before == run(['ip', '-j', 'route', 'show', 'default']).stdout, 'host default route changed'
        return result.returncode
    children = []; files = []; namespaces = []; addressing = None
    original = os.open('/proc/self/ns/net', os.O_RDONLY)
    report = dict(status='FAIL', scope='Real OS NetworkManager/DHCP and Avahi in isolated mount/network namespaces; no physical modem or carrier validation')
    stamp = str(os.getpid())[-5:]
    client, server = 'mpdc'+stamp, 'mpds'+stamp
    cdevs = ['dc'+stamp+str(i) for i in range(2)]
    sdevs = ['ds'+stamp+str(i) for i in range(2)]
    def spawn(args, tag, env=None):
        stream = (out/(tag+'.log')).open('w'); files.append(stream)
        child = subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT,
            env=env, start_new_session=True); children.append(child); return child
    def stop(child):
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL); child.wait()
    def ns(name, *args):
        return ['ip', 'netns', 'exec', name, *args]
    try:
        # All mounts affect this test process and descendants only.
        for target in ('/run/NetworkManager', '/var/lib/NetworkManager', '/etc/NetworkManager'):
            run(['mount', '-t', 'tmpfs', '-o', 'mode=0755', 'tmpfs', target])
        Path('/etc/NetworkManager/system-connections').mkdir(mode=0o700)
        config = out/'NetworkManager.conf'
        config.write_text('[main]\nplugins=keyfile\ndhcp=internal\ndns=none\nno-auto-default=*\n[device-test]\nmatch-device=interface-name:dc*\nmanaged=1\n')
        for name in (client, server):
            run(['ip', 'netns', 'add', name]); namespaces.append(name)
            run(ns(name, 'ip', 'link', 'set', 'lo', 'up'))
        for i in range(2):
            run(['ip', 'link', 'add', cdevs[i], 'type', 'veth', 'peer', 'name', sdevs[i]])
            for name, dev in ((client, cdevs[i]), (server, sdevs[i])):
                run(['ip', 'link', 'set', dev, 'netns', name]); run(ns(name, 'ip', 'link', 'set', dev, 'up'))
        run(ns(server, 'ip', 'addr', 'add', '172.28.241.1/24', 'dev', sdevs[0]))
        fd = os.open('/run/netns/'+client, os.O_RDONLY)
        try:
            if ctypes.CDLL(None, use_errno=True).setns(fd, 0x40000000):
                raise OSError(ctypes.get_errno(), 'setns client')
        finally:
            os.close(fd)
        # setns changes netlink but leaves the old sysfs mount in place.
        # NM's udev/platform inventory needs sysfs from this network namespace.
        run(['mount', '-t', 'sysfs', '-o', 'ro', 'sysfs', '/sys'])
        bus = out/'system-bus.sock'; bus_config = out/'bus.conf'
        bus_config.write_text('<busconfig><type>system</type><listen>unix:path='+str(bus)+'</listen><policy context="default"><allow user="root"/><allow own="*"/><allow send_destination="*"/><allow receive_sender="*"/></policy></busconfig>')
        spawn(['dbus-daemon', '--nofork', '--nopidfile', '--config-file='+str(bus_config)], 'private-dbus')
        os.environ['DBUS_SYSTEM_BUS_ADDRESS'] = 'unix:path='+str(bus)
        deadline = time.monotonic()+5
        while not bus.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        empty = out/'empty-nm-conf'; empty.mkdir(exist_ok=True)
        spawn(['NetworkManager', '--debug', '--config='+str(config),
               '--config-dir='+str(empty), '--system-config-dir='+str(empty),
               '--pid-file=/run/NetworkManager/NetworkManager.pid', '--log-level=INFO'], 'private-nm')
        deadline = time.monotonic()+8
        while time.monotonic() < deadline:
            probe = subprocess.run(['nmcli', '-g', 'RUNNING', 'general'], capture_output=True, text=True)
            if probe.returncode == 0 and probe.stdout.strip() == 'running':
                break
            time.sleep(.2)
        else:
            raise RuntimeError('private NetworkManager did not acquire its private D-Bus')
        report['private_nm_devices_before'] = run(['nmcli', '-t', '-f', 'DEVICE,TYPE,STATE', 'device']).stdout
        for device in cdevs:
            # NM treats a veth without a udev database entry as unmanaged.
            # Enroll only the test NICs on this private bus, as the root
            # production profile enrolls real OS-managed physical devices.
            run(['nmcli', 'device', 'set', device, 'managed', 'yes'])
        time.sleep(.5)
        def dhcp(address, tag):
            return spawn(ns(server, 'dnsmasq', '--no-daemon', '--port=0', '--bind-interfaces',
                '--interface='+sdevs[0], '--dhcp-authoritative', '--dhcp-lease-max=1',
                '--dhcp-range='+address+','+address+',255.255.255.0,30s',
                '--dhcp-leasefile='+str(out/(tag+'.leases')), '--pid-file='+str(out/(tag+'.pid'))), tag)
        dhcp_server = dhcp('172.28.241.10', 'lease-first')
        class TestAddresses(Addresses):
            def inventory(self):
                return [r for r in json.loads(self.read(['ip', '-j', 'address'])) if r['ifname'] in cdevs]
        addressing = TestAddresses(dict(include=cdevs, dhcp=True), out/'acquisition', ROOT/'bringup/autoip-action.sh')
        def wait_for(address, seconds):
            deadline = time.monotonic()+seconds
            last = None
            while time.monotonic() < deadline:
                last = addressing.tick()
                (out/'latest.json').write_text(json.dumps(last, indent=2))
                rows = {r['interface']: r for r in last['interfaces']}
                ips = {n: {a['local'] for a in rows[n]['addresses'] if a['family'] == 'inet'} for n in cdevs}
                if address in ips[cdevs[0]] and all(any(v.startswith('169.254.') for v in ips[n]) for n in cdevs):
                    return last
                time.sleep(.5)
            raise TimeoutError('OS acquisition/renewal did not converge: '+json.dumps(last))
        first = wait_for('172.28.241.10', 40); report['initial_dhcp_and_two_link_local'] = first
        stop(dhcp_server); dhcp('172.28.241.20', 'lease-renewed')
        # No nmcli down/up, manual IP or application restart: let T1 renew,
        # receive the authoritative NACK, and negotiate the new lease.
        # dnsmasq 2.90 clamps its minimum lease to 120 seconds. Give the
        # unmodified NM client time to reach T1; do not call a manual renewal.
        renewed = wait_for('172.28.241.20', 145); report['renewed'] = renewed
        ips = [a['local'] for r in renewed['interfaces'] for a in r['addresses'] if a['family'] == 'inet']
        assert '172.28.241.10' not in ips, 'old DHCP address retained'
        assert not json.loads(run(['ip', '-j', 'route', 'show', 'default']).stdout), 'test DHCP changed default'
        report.update(status='PASS', automatic_lease_change=True,
                      host_network_manager_contacted=False, main_default_route_added=False)
    except Exception as error:
        report['error'] = type(error).__name__+': '+str(error)
        try:
            report['private_nm_devices_after'] = run(['nmcli', '-t', '-f', 'DEVICE,TYPE,STATE', 'device']).stdout
        except Exception:
            pass
    finally:
        if addressing:
            addressing.close()
        for child in reversed(children):
            stop(child)
        for stream in files:
            stream.close()
        ctypes.CDLL(None, use_errno=True).setns(original, 0x40000000); os.close(original)
        for name in namespaces:
            subprocess.run(['ip', 'netns', 'del', name], capture_output=True, timeout=5)
        (out/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps(dict(status=report['status'], error=report.get('error'))), flush=True)
    return report['status'] != 'PASS'


if __name__ == '__main__':
    raise SystemExit(main())
