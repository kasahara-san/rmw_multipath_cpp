"""Physical L2 endpoints inside an existing, approved OMR server namespace.

Only owned macvlan/ipvlan L2 children are added. Physical parent NICs, the container's
management veth, application processes and default routes stay in place.
Avahi performs RFC3927 address selection, probing and conflict defence.
"""
import fnmatch
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from .omr_links import root_file, Links


def run(argv, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, timeout=8,
                          check=True, **kwargs).stdout


class ServerLinks:
    def __init__(self, profile):
        self.settings = json.loads(root_file(profile).read_text())
        allowed = {'machine', 'unit', 'include', 'exclude', 'address_status',
                   'state_directory', 'runtime_status', 'autoip_hook', 'link_kind',
                   'stock_omr_reconciler'}
        if set(self.settings)-allowed:
            raise ValueError('unsupported server L2 delegation setting')
        for key in ('machine', 'unit'):
            if not re.fullmatch(r'[A-Za-z0-9_.@-]+', self.settings[key]):
                raise ValueError('invalid approved container identity')
        if not self.settings['include']:
            raise ValueError('explicit physical interface enrollment is required')
        self.kind = self.settings.get('link_kind', 'macvlan')
        if self.kind not in ('macvlan', 'ipvlan'):
            raise ValueError('server physical L2 provider must be macvlan or ipvlan')
        if type(self.settings.get('stock_omr_reconciler', True)) is not bool:
            raise ValueError('stock_omr_reconciler must be boolean')
        root_file(self.settings['autoip_hook'])
        self.state = Path(self.settings['state_directory'])
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        root_file(self.state, private=True)
        self.saved = self.state/'resources.json'
        self.resources = json.loads(root_file(self.saved, True).read_text()) if self.saved.exists() else {}
        # avahi-autoipd caches by MAC, including when --no-chroot is set.
        # IPVLAN shares its parent's MAC: sharing the host cache would make
        # the host adopt the child's lease after a carrier flap.
        self.cache = self.state/'avahi-cache'
        self.cache.mkdir(mode=0o700, exist_ok=True)
        root_file(self.cache, True)

    def leader(self):
        props = dict(line.split('=', 1) for line in run([
            'machinectl', 'show', self.settings['machine'], '-p', 'Unit', '-p', 'Leader', '-p', 'Service'
        ]).splitlines())
        if props.get('Unit') != self.settings['unit'] or props.get('Service') != 'systemd-nspawn':
            raise PermissionError('container is not the approved nspawn unit')
        leader = int(props['Leader'])
        main = int(run(['systemctl', 'show', self.settings['unit'], '-p', 'MainPID', '--value']))
        exe = Path('/proc')/str(main)/'exe'
        if exe.resolve() != Path('/usr/bin/systemd-nspawn').resolve():
            raise PermissionError('approved unit is not running the system nspawn executable')
        root_file(exe)
        if leader <= 1:
            raise RuntimeError('waiting for the approved server container')
        group = run(['systemctl', 'show', self.settings['unit'], '-p', 'ControlGroup', '--value']).strip()
        if not any(row.split(':', 2)[-1].startswith(group+'/') or row.split(':', 2)[-1] == group
                   for row in (Path('/proc')/str(leader)/'cgroup').read_text().splitlines()):
            raise PermissionError('container leader is outside the approved service cgroup')
        return leader, (Path('/proc')/str(leader)/'ns/net').stat().st_ino

    def ns(self, leader, *argv, **kwargs):
        return run(['nsenter', '-t', str(leader), '-n', '--', *argv], **kwargs)

    def nft(self, leader, *argv, **kwargs):
        # Ubuntu 22.04's host nft cannot decode newer OMR interval/wildcard
        # interface expressions. Use the approved container's matching CLI
        # and libraries, while passing the rule batch through stdin only.
        self.namespace_file(leader, '/usr/sbin/nft')
        return run(['nsenter', '-t', str(leader), '-n', '-m', '-r', '--',
                    '/usr/sbin/nft', *argv], **kwargs)

    @staticmethod
    def namespace_file(leader, value, private=False):
        """Validate the real container file, preserving proc's root magic link.

        Path.resolve() would turn /proc/PID/root into '/' in the caller's
        filesystem and accidentally inspect a different host file.
        """
        import stat
        inside = Path(value)
        if not inside.is_absolute() or '..' in inside.parts:
            raise ValueError('absolute container file path required')
        path = Path('/proc')/str(leader)/'root'/inside.relative_to('/')
        info = path.stat()
        if info.st_uid != 0 or info.st_mode & (0o077 if private else 0o022) or not stat.S_ISREG(info.st_mode):
            raise PermissionError('container file must be regular, root-owned and protected')
        return path

    def device(self, leader, resource):
        rows = json.loads(self.ns(leader, 'ip', '-j', '-d', 'link', 'show'))
        row = next((r for r in rows if r['ifname'] == resource['name']), None)
        if row and (row.get('address') != resource['mac'] or
                    row.get('linkinfo', {}).get('info_kind') != resource.get('kind', 'macvlan') or
                    row.get('link_index') != resource['parent_ifindex']):
            raise PermissionError('existing namespace interface is not the owned physical child')
        return row

    def delegate_mptcp(self):
        """Exclude only our verified L2 children from stock VPS reconciliation.

        OMR VPS's ten-second loop otherwise turns MPTCP off on every
        non-default interface, removing live endpoints behind our manager.
        """
        leader,inode=self.leader()
        reconciler = Path('/proc')/str(leader)/'root/usr/local/bin/omr-service'
        if self.settings.get('stock_omr_reconciler', True):
            source=self.namespace_file(leader,'/usr/local/bin/omr-service').read_text()
            if '# rmw_multipath: preserve root-delegated endpoint interfaces' not in source:
                raise RuntimeError('OMR endpoint ownership guard is absent; rerun guard-omr-mptcp.py before admitting MPTCP paths')
        elif reconciler.exists():
            # Skipping the ownership guard is safe only for a dedicated OMR
            # Server namespace where the stock ten-second endpoint reconciler
            # is absent.  Never silently bypass an installed reconciler.
            raise RuntimeError('stock OMR reconciler exists but its ownership guard is disabled')
        resources=json.loads(root_file(self.saved,True).read_text())
        names=[]
        for resource in resources.values():
            if resource['namespace_inode']==inode and self.device(leader,resource):
                names.append(resource['name'])
        directory=Path('/proc')/str(leader)/'root/run/rmw-multipath'
        directory.mkdir(mode=0o700,exist_ok=True)
        info=directory.stat()
        if directory.is_symlink() or info.st_uid!=0 or info.st_mode&0o077:
            raise PermissionError('protected container delegation directory required')
        target=directory/'mptcp-owned-interfaces'
        content=''.join(name+'\n' for name in sorted(names))
        if target.exists() and self.namespace_file(leader,'/run/rmw-multipath/mptcp-owned-interfaces',True).read_text()==content:
            return
        pending=directory/'mptcp-owned-interfaces.pending'
        pending.write_text(content);pending.chmod(0o600);pending.replace(target)

    @staticmethod
    def stop(resource):
        result = subprocess.run(['systemctl', 'stop', resource['unit']], capture_output=True,
                                text=True, timeout=8)
        if result.returncode and 'not loaded' not in result.stderr:
            raise RuntimeError(result.stderr)

    def lease_hook(self, leader, resource, event):
        lease = self.state/'leases'/(resource['name']+'.addr')
        if not lease.exists():
            return
        address, index = root_file(lease, True).read_text().split()
        current = self.device(leader, resource)
        if (not current or int(index) != current['ifindex']) and event != 'STOP':
            return
        if not ipaddress.ip_address(address).is_link_local:
            raise ValueError('owned Avahi lease is not IPv4 Link-Local')
        env = dict(os.environ, RMW_MULTIPATH_LL_TABLE=str(62000+int(index)),
            RMW_MULTIPATH_LL_RULE_PRIORITY=str(17000+int(index)),
            RMW_MULTIPATH_LL_IFINDEX=index, RMW_MULTIPATH_LL_INDEX_DERIVED='1',
            RMW_MULTIPATH_LL_STATE_DIRECTORY=str(self.state/'leases'))
        self.ns(leader, self.settings['autoip_hook'], event, resource['name'], address, env=env)

    def tick(self):
        now = time.time()
        inventory = json.loads(root_file(self.settings['address_status']).read_text())
        if not 0 <= now-inventory['acquired_at'] <= min(inventory['ttl_seconds'], 10):
            raise RuntimeError('physical interface inventory is STALE')
        leader, inode = self.leader()
        eligible = {}
        for row in inventory['interfaces']:
            name = row['interface']; base = Path('/sys/class/net')/name
            if not any(fnmatch.fnmatchcase(name, p) for p in self.settings['include']):
                continue
            if any(fnmatch.fnmatchcase(name, p) for p in self.settings.get('exclude', [])):
                continue
            if not (base/'device').exists():
                continue
            # A station-mode Wi-Fi device cannot transmit a second macvlan
            # source MAC without 4-address support.  IPVLAN L2 deliberately
            # shares the enrolled parent MAC and is valid for that topology.
            if (base/'wireless').exists() and self.kind != 'ipvlan':
                continue
            if (base/'type').read_text().strip() != '1':
                continue
            mac = (base/'address').read_text().strip()
            token = hashlib.sha256(('multipath-server-l2:'+mac).encode()).hexdigest()[:10]
            eligible[token] = dict(interface=name, carrier=bool(row['carrier']),
                parent_ifindex=int((base/'ifindex').read_text()), parent_mac=mac,
                parent_addresses=[a['local'] for a in row['addresses'] if a['family'] == 'inet'])
        for token, resource in list(self.resources.items()):
            parent = eligible.get(token)
            same = resource['namespace_inode'] == inode
            if same and parent and resource['parent_ifindex'] == parent['parent_ifindex'] and resource.get('kind', 'macvlan') == self.kind:
                continue
            self.stop(resource)
            self.lease_hook(leader, resource, 'STOP')
            if same and self.device(leader, resource):
                self.ns(leader, 'ip', 'link', 'del', resource['name'])
            del self.resources[token]
        for token, parent in eligible.items():
            if not parent['carrier'] and token not in self.resources:
                continue
            if token not in self.resources:
                resource = dict(parent, name='mp'+token,
                    mac=(parent['parent_mac'] if self.kind == 'ipvlan' else
                         '02:'+':'.join(token[i:i+2] for i in range(0, 10, 2))), kind=self.kind,
                    namespace_inode=inode, unit='multipath-server-autoip-'+token+'.service')
                # Persist the ownership journal before creating resources.
                self.resources[token] = resource
                Links._write(self.saved, self.resources, 0o600)
            resource = self.resources[token]
            row = self.device(leader, resource)
            if not row:
                # A failed move is recoverable; never adopt another host NIC.
                existing = subprocess.run(['ip', '-j', '-d', 'link', 'show', resource['name']],
                                          capture_output=True, text=True)
                if existing.returncode == 0:
                    host = json.loads(existing.stdout)[0]
                    if host.get('address') != resource['mac'] or host.get('linkinfo', {}).get('info_kind') != self.kind or host.get('link_index') != parent['parent_ifindex']:
                        raise PermissionError('host child name is already used by another interface')
                else:
                    args = ['ip', 'link', 'add', 'link', parent['interface'], 'name', resource['name']]
                    if self.kind == 'macvlan':
                        args += ['address', resource['mac'], 'type', 'macvlan', 'mode', 'bridge']
                    else:
                        # IPVLAN L2 shares the parent's MAC. VM bridges and
                        # carrier devices may filter additional source MACs.
                        args += ['type', 'ipvlan', 'mode', 'l2']
                    run(args)
                run(['ip', 'link', 'set', resource['name'], 'netns', str(leader)])
            self.ns(leader, 'ip', 'link', 'set', resource['name'], 'up' if parent['carrier'] else 'down')
            resource.update(parent)
            row = self.device(leader, resource)
            if parent['carrier']:
                # Limit ARP replies to the correct physical L2 endpoint.
                for setting, value in (('arp_ignore', '1'), ('arp_announce', '2')):
                    self.ns(leader, 'sysctl', '-q', '-w',
                            'net.ipv4.conf.'+resource['name']+'.'+setting+'='+value)
            active = subprocess.run(['systemctl', 'is-active', '--quiet', resource['unit']], timeout=3).returncode == 0
            if self.kind == 'ipvlan' and active:
                current = json.loads(self.ns(leader, 'ip', '-j', '-4', 'addr', 'show', 'dev', resource['name']))
                conflicts = [a for r in current for a in r.get('addr_info', [])
                             if a['local'] in parent['parent_addresses']]
                if conflicts:
                    # Shared-MAC ARP cannot distinguish our own namespaces.
                    # Keep the parent's existing IP; only relinquish this
                    # owned child lease and ask Avahi to probe a new candidate.
                    self.stop(resource); active = False
                    for address in conflicts:
                        if ipaddress.ip_address(address['local']).is_link_local:
                            # Older units killed Avahi's STOP hook together
                            # with its dispatcher, leaving an orphan alias.
                            # This owned child is exclusively managed here.
                            subprocess.run(['nsenter', '-t', str(leader), '-n', '--',
                                'ip', '-4', 'addr', 'del', address['local']+'/'+str(address['prefixlen']),
                                'dev', resource['name']], capture_output=True, timeout=3)
            if not active and parent['carrier']:
                # Reap a leftover lease from an older dispatcher killed
                # before its STOP callout completed. Never restore it while
                # a new Avahi process is still probing another address.
                self.lease_hook(leader, resource, 'STOP')
                # Unique ifindex-derived table/rule inside this namespace.
                index = row['ifindex']
                candidate = []
                if self.kind == 'ipvlan':
                    seed = int(token, 16)
                    for offset in range(65536):
                        value = (seed+offset) % (254*256)
                        address = '169.254.'+str(1+value//256)+'.'+str(value%256)
                        if address not in parent['parent_addresses']:
                            candidate = ['--start='+address]; break
                run(['systemd-run', '--quiet', '--collect', '--unit='+resource['unit'],
                    '--property=Restart=on-failure', '--property=RestartSec=2',
                    '--property=KillMode=mixed', '--property=TimeoutStopSec=15',
                    '--property=BindPaths='+str(self.cache)+':/var/lib/avahi-autoipd',
                    '--setenv=RMW_MULTIPATH_LL_TABLE='+str(62000+index),
                    '--setenv=RMW_MULTIPATH_LL_RULE_PRIORITY='+str(17000+index),
                    '--setenv=RMW_MULTIPATH_LL_IFINDEX='+str(index),
                    '--setenv=RMW_MULTIPATH_LL_INDEX_DERIVED=1',
                    '--setenv=RMW_MULTIPATH_LL_STATE_DIRECTORY='+str(self.state/'leases'),
                    '/usr/bin/nsenter', '-t', str(leader), '-n', '--', '/usr/sbin/avahi-autoipd',
                    '--no-drop-root', '--no-chroot', '--force-bind', *candidate,
                    '--script='+self.settings['autoip_hook'], resource['name']])
            elif active and parent['carrier']:
                # Carrier propagation may remove routes without making Avahi
                # relinquish its defended address. Repair only its locked
                # current lease, exactly as for the physical host NIC.
                self.lease_hook(leader, resource, 'RECONCILE')
        Links._write(self.saved, self.resources, 0o600)
        addresses = json.loads(self.ns(leader, 'ip', '-j', '-4', 'addr', 'show'))
        links = []
        for resource in self.resources.values():
            row = next((r for r in addresses if r['ifname'] == resource['name']), {})
            ips = [a['local'] for a in row.get('addr_info', []) if ipaddress.ip_address(a['local']).is_link_local]
            links.append(dict(resource, guest_interface=resource['name'], guest_addresses=ips,
                              namespace_leader=leader))
        return dict(state='L2_READY' if any(r['carrier'] and r['guest_addresses'] for r in links)
                    else 'L2_ADDRESS_PENDING', acquired_at=now, ttl_seconds=8,
                    provider='omr_server_namespace', namespace_leader=leader, links=links,
                    scope='Physical '+self.kind+' L2 addressing only; authenticated peer and VPN delivery are separate')


def main(profile):
    if os.geteuid():
        raise PermissionError('server namespace management requires the root service')
    worker = ServerLinks(profile); stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    while not stopped:
        try:
            status = worker.tick()
        except Exception as error:
            status = dict(state='UNKNOWN', acquired_at=time.time(), ttl_seconds=8,
                          error=str(error), links=[])
        Links._write(Path(worker.settings['runtime_status']), status, 0o644)
        for _ in range(20):
            if stopped:
                break
            time.sleep(.1)
