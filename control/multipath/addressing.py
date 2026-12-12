"""Root-side IP acquisition using NetworkManager DHCP and Avahi RFC3927.

Existing profiles, static addresses, DNS and management routes are preserved.
Only administrator-delegated physical NICs are eligible. Avahi owns ARP
probing and conflict defence; this module never invents a link-local address.
"""
import fnmatch
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time


def cellular(name):
    """A cellular modem (WWAN, no ARP): it is routed by the OS, never shared at L2."""
    base = Path('/sys/class/net')/name
    try:
        uevent = (base/'uevent').read_text()
        flags = int((base/'flags').read_text(), 16)
    except (OSError, ValueError):
        return False
    return 'DEVTYPE=wwan' in uevent.split() or bool(flags & 0x80)   # IFF_NOARP


def wireless(name):
    return (Path('/sys/class/net')/name/'wireless').exists()


class Addresses:
    def __init__(self, settings, state, hook):
        self.settings = settings
        self.state = Path(state)
        self.hook = str(hook)
        self.processes = {}
        self.instances = {}
        self.slots = {}
        self.errors = {}
        self.networkmanager_autoconnect = settings.get('networkmanager_autoconnect', False)
        if type(self.networkmanager_autoconnect) is not bool:
            raise ValueError('networkmanager_autoconnect must be boolean')
        self.nm_profiles = {}
        self.nm_ready = set()
        nm_profiles = self.state/'networkmanager-profiles.json'
        if nm_profiles.exists():
            value = json.loads(nm_profiles.read_text())
            if not isinstance(value, dict) or any(
                    not re.fullmatch(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}', mac) or
                    not re.fullmatch(r'[0-9a-f-]{36}', uuid)
                    for mac, uuid in value.items()):
                raise ValueError('invalid saved NetworkManager profile inventory')
            self.nm_profiles = value
        if not settings.get('include'):
            raise ValueError('root-approved include patterns are required')
        start = settings.get('table_start', 60000)
        end = settings.get('table_end', 60063)
        if not (isinstance(start, int) and isinstance(end, int) and 10000 <= start <= end < 2**31):
            raise ValueError('invalid dedicated route-table range')
        self.table_start, self.table_end = start, end
        self.rule_start = settings.get('rule_priority_start', 16000)
        if not isinstance(self.rule_start, int) or not 1000 <= self.rule_start <= 30000-(end-start):
            raise ValueError('invalid dedicated rule-priority range')
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.state.stat().st_uid != os.getuid() or self.state.stat().st_mode & 0o077:
            raise PermissionError('IP acquisition state must be private and owned by the service')
        saved = self.state/'slots.json'
        if saved.exists():
            self.slots = json.loads(saved.read_text())
            if any(type(v) is not int or not start <= v <= end for v in self.slots.values()):
                raise ValueError('saved route slots are outside the delegated range')

    @staticmethod
    def read(argv):
        return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=8).stdout

    def inventory(self):
        links = json.loads(self.read(['ip', '-j', 'address']))
        management = set(self.settings.get('management_interfaces', []))
        allowed_defaults = set(self.settings.get('allow_default_route_interfaces', []))
        defaults = json.loads(self.read(['ip', '-4', '-j', 'route', 'show', 'default']))
        self.keep_default_route_off_data(defaults, management | allowed_defaults)
        management.update(r['dev'] for r in defaults
                          if r.get('dev') and r['dev'] not in allowed_defaults)
        result = []
        for row in links:
            name = row['ifname']
            if name in management or not (Path('/sys/class/net')/name/'device').exists():
                continue
            if cellular(name):
                continue
            if self.settings.get('wired_only') and wireless(name):
                continue
            if not any(fnmatch.fnmatchcase(name, p) for p in self.settings['include']):
                continue
            if any(fnmatch.fnmatchcase(name, p) for p in self.settings.get('exclude', [])):
                continue
            result.append(row)
        return result

    def eligible(self, name):
        """A delegated data NIC: physical and matched by include, not by exclude."""
        return ((Path('/sys/class/net')/name/'device').exists() and not cellular(name) and
                not (self.settings.get('wired_only') and wireless(name)) and
                any(fnmatch.fnmatchcase(name, p) for p in self.settings['include']) and
                not any(fnmatch.fnmatchcase(name, p) for p in self.settings.get('exclude', [])))

    def keep_default_route_off_data(self, defaults, reserved):
        """A newly plugged data NIC must not take the default route.

        NetworkManager gives an unknown NIC its own DHCP profile, which takes a
        default route that can win over the management NIC and cut SSH and
        Internet access.  Such a profile is set to never-default and reapplied;
        the NIC is then a data path on the next tick."""
        if not self.settings.get('data_never_default'):
            return
        for name in sorted({r['dev'] for r in defaults if r.get('dev')} - reserved):
            if not self.eligible(name):
                continue
            try:
                values = self.read(['nmcli', '-g', 'GENERAL.NM-MANAGED,GENERAL.CON-UUID',
                                    'device', 'show', name]).splitlines()
                if len(values) != 2 or values[0] != 'yes' or not re.fullmatch(r'[0-9a-f-]{36}', values[1]):
                    continue
                self.read(['nmcli', 'connection', 'modify', 'uuid', values[1],
                           'ipv4.never-default', 'yes', 'ipv6.never-default', 'yes'])
                self.read(['nmcli', 'device', 'reapply', name])
            except (OSError, subprocess.SubprocessError) as error:
                self.errors[name] = 'could not keep the default route off this data NIC: ' + str(error)

    def slot(self, name):
        if name in self.slots:
            return self.slots[name]
        occupied = {int(v) for v in self.slots.values()}
        rules = json.loads(self.read(['ip', '-4', '-j', 'rule']))
        occupied.update(int(r['table']) for r in rules if str(r.get('table', '')).isdigit())
        routes = json.loads(self.read(['ip', '-4', '-j', 'route', 'show', 'table', 'all']))
        occupied.update(int(r['table']) for r in routes if str(r.get('table', '')).isdigit())
        for table in range(self.table_start, self.table_end+1):
            priority = self.rule_start+table-self.table_start
            if table in occupied or any(r.get('priority') == priority for r in rules):
                continue
            self.slots[name] = table
            temporary = self.state/'slots.new'
            temporary.write_text(json.dumps(self.slots))
            os.replace(temporary, self.state/'slots.json')
            return table
        raise RuntimeError('approved IP acquisition table range is exhausted')

    def save_nm_profiles(self):
        temporary = self.state/'networkmanager-profiles.new'
        temporary.write_text(json.dumps(self.nm_profiles, sort_keys=True))
        temporary.chmod(0o600)
        os.replace(temporary, self.state/'networkmanager-profiles.json')

    def networkmanager(self, row):
        """Reconnect only the profile previously observed on this delegated NIC."""
        if not self.networkmanager_autoconnect:
            return
        name = row['ifname']; mac = row.get('address', '').lower()
        if not re.fullmatch(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}', mac):
            raise ValueError('delegated interface has no stable MAC address')
        values = self.read(['nmcli', '-g',
            'GENERAL.STATE,GENERAL.NM-MANAGED,GENERAL.CON-UUID',
            'device', 'show', name]).splitlines()
        if len(values) != 3 or values[1] != 'yes':
            return
        state, _, active_uuid = values
        if re.fullmatch(r'[0-9a-f-]{36}', active_uuid):
            if self.nm_profiles.get(mac) != active_uuid:
                self.nm_profiles[mac] = active_uuid
                self.save_nm_profiles()
        profile = self.nm_profiles.get(mac)
        if not profile:
            return
        if profile not in self.nm_ready:
            current = self.read(['nmcli', '-g', 'connection.autoconnect',
                                 'connection', 'show', 'uuid', profile]).strip()
            if current != 'yes':
                self.read(['nmcli', 'connection', 'modify', 'uuid', profile,
                           'connection.autoconnect', 'yes'])
            self.nm_ready.add(profile)
        if state.startswith('30 '):
            # Asynchronous activation avoids blocking discovery on association
            # while preserving the exact saved PSK/certificate profile.
            self.read(['nmcli', '--wait', '0', 'connection', 'up', 'uuid',
                       profile, 'ifname', name])

    def dhcp(self, row):
        # NetworkManager 1.36 has no DHCP+LL fallback property. Leave active
        # manual/DHCP profiles alone, and use independent Avahi for RFC3927.
        # Create an auto profile only for a managed, unconfigured NIC.
        if any(a.get('family') == 'inet' and not a.get('local', '').startswith('169.254.')
               for a in row.get('addr_info', [])) or not self.settings.get('dhcp', True):
            return
        name = row['ifname']
        state = self.read(['nmcli', '-g', 'GENERAL.STATE', 'device', 'show', name])
        if not state.startswith('30 '):  # managed/disconnected, never unmanaged
            return
        profile = 'multipath-dhcp-'+name
        profiles = self.read(['nmcli', '-t', '-f', 'NAME', 'connection', 'show']).splitlines()
        if profile not in profiles:
            self.read(['nmcli', 'connection', 'add', 'type', 'ethernet', 'ifname', name,
                       'con-name', profile, 'ipv4.method', 'auto', 'ipv4.never-default', 'yes',
                       'ipv4.ignore-auto-dns', 'yes', 'ipv6.method', 'disabled'])
        # Asynchronous activation: a missing DHCP server must not block other NICs.
        self.read(['nmcli', '--wait', '0', 'connection', 'up', profile])

    def tick(self):
        rows = self.inventory()
        for row in rows:
            try:
                self.networkmanager(row)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self.errors[row['ifname']] = str(error)
        # PPP/raw-IP modems are managed by the OS and cannot run ARP/DAD.
        available = {r['ifname'] for r in rows if 'LOWER_UP' in r.get('flags', [])
                     and r.get('link_type') == 'ether'}
        indexes = {r['ifname']: r['ifindex'] for r in rows}
        for name, (process, stream) in list(self.processes.items()):
            if name not in available or process.poll() is not None or self.instances.get(name) != indexes[name]:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill(); process.wait()
                stream.close()
                self.processes.pop(name)
                self.instances.pop(name, None)
        for row in rows:
            name = row['ifname']
            if name not in available or name in self.processes:
                continue
            try:
                self.dhcp(row)
                table = self.slot(name)
                env = dict(os.environ, RMW_MULTIPATH_LL_TABLE=str(table),
                           RMW_MULTIPATH_LL_RULE_PRIORITY=str(self.rule_start+table-self.table_start),
                           RMW_MULTIPATH_LL_IFINDEX=str(row['ifindex']),
                           RMW_MULTIPATH_LL_STATE_DIRECTORY=str(self.state/'leases'))
                stream = (self.state/(name+'.log')).open('a')
                process = subprocess.Popen(['/usr/sbin/avahi-autoipd', '--no-drop-root',
                    '--no-chroot', '--force-bind', '--script='+self.hook, name],
                    env=env, stdout=stream, stderr=subprocess.STDOUT)
                self.processes[name] = (process, stream)
                self.instances[name] = row['ifindex']
                self.errors.pop(name, None)
            except Exception as error:
                self.errors[name] = str(error)
        for row in rows:
            name = row['ifname']
            owned = self.processes.get(name)
            if not owned or owned[0].poll() is not None:
                continue
            lease = self.state/'leases'/(name+'.addr')
            try:
                address, index = lease.read_text().split()
                if int(index) != row['ifindex']:
                    continue
                # Avahi still owns/defends this lease, but NM may remove its
                # kernel address/routes during DHCP activation or expiry.
                # The locked hook checks the lease again before restoring it.
                table = self.slots[name]
                env = dict(os.environ, RMW_MULTIPATH_LL_TABLE=str(table),
                    RMW_MULTIPATH_LL_RULE_PRIORITY=str(self.rule_start+table-self.table_start),
                    RMW_MULTIPATH_LL_IFINDEX=str(row['ifindex']),
                    RMW_MULTIPATH_LL_STATE_DIRECTORY=str(self.state/'leases'))
                subprocess.run([self.hook, 'RECONCILE', name, address], env=env,
                    capture_output=True, text=True, check=True, timeout=3)
            except (OSError, ValueError):
                pass
            except subprocess.SubprocessError as error:
                self.errors[name] = str(error)
        # Report addresses from the kernel, not from an Avahi log or PID alone.
        current = {r['ifname']: r for r in self.inventory()}
        return dict(acquired_at=time.time(), ttl_seconds=8, interfaces=[dict(
            interface=name, carrier='LOWER_UP' in row.get('flags', []),
            ifindex=row['ifindex'], mac=row.get('address'),
            link_local_supported=row.get('link_type')=='ether',
            provider='NetworkManager/Avahi' if row.get('link_type')=='ether' else 'OS IP configuration (ARP Link-Local unavailable)',
            addresses=row.get('addr_info', []), route_table=self.slots.get(name),
            acquisition_process_running=name in self.processes and self.processes[name][0].poll() is None,
            error=self.errors.get(name)) for name, row in current.items()])

    def close(self):
        for process, stream in self.processes.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()
            stream.close()
        self.processes.clear()


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', required=True, type=Path)
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--hook', required=True, type=Path)
    parser.add_argument('--status', required=True, type=Path)
    args = parser.parse_args()
    for path in (args.profile, args.hook):
        st = path.stat()
        if st.st_uid != 0 or st.st_mode & 0o022:
            raise PermissionError('IP service inputs must be root-owned and not writable by other users')
    addresses = Addresses(json.loads(args.profile.read_text()), args.state, args.hook)
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not stopped:
            status = addresses.tick()
            temporary = args.status.with_suffix('.new')
            temporary.write_text(json.dumps(status))
            temporary.chmod(0o644)
            os.replace(temporary, args.status)
            for _ in range(20):
                if stopped:
                    break
                time.sleep(.1)
    finally:
        addresses.close()


if __name__ == '__main__':
    main()
