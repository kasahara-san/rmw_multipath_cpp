"""Attach an OMR QEMU NIC directly to an approved physical Ethernet link.

macvtap terminates the guest's DHCP/IPv4LL at physical L2. It does not route
169.254/16 through the host's private TAP gateway. Existing NICs stay intact.
"""
import array
import hashlib
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import time


class Monitor:
    def __init__(self, path, expected_pid=None,expected_uid=0):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(5)
        self.socket.connect(str(path))
        if expected_pid is not None:
            pid,uid,_=struct.unpack('3i',self.socket.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if pid!=expected_pid or uid!=expected_uid:
                self.socket.close()
                raise PermissionError('monitor peer is not the approved QEMU process')
        self.read()

    def read(self):
        data = b''
        while b'(qemu)' not in data:
            block = self.socket.recv(65536)
            if not block:
                raise RuntimeError('QEMU monitor closed before command result')
            data += block
        return data.decode(errors='replace')

    def command(self, command, fd=None):
        if '\n' in command or '\r' in command:
            raise ValueError('invalid QEMU monitor command')
        if fd is None:
            self.socket.sendall(command.encode()+b'\n')
        else:
            self.socket.sendmsg([command.encode()+b'\n'], [(socket.SOL_SOCKET,
                socket.SCM_RIGHTS, array.array('i', [fd]))])
        result = self.read()
        if any(marker in result for marker in ('Error:', 'unknown command:', 'Invalid parameter',
                                               'not found', 'is in use', 'Duplicate ID')):
            raise RuntimeError(result)
        return result

    def close(self):
        self.socket.close()


def attach(interface, monitor, prefix='mpl2',expected_pid=None,expected_uid=0):
    if not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,15}', interface):
        raise ValueError('invalid physical interface')
    physical = Path('/sys/class/net')/interface
    if not (physical/'device').exists():
        raise ValueError('a physical NIC is required')
    identity = (physical/'address').read_text().strip()
    token = hashlib.sha256(identity.encode()).hexdigest()[:10]
    name = prefix+token[:10]
    if not re.fullmatch('[a-z][a-z0-9]{1,14}', name):
        raise ValueError('invalid owned macvtap prefix')
    mac = '02:'+':'.join(token[i:i+2] for i in range(0, 10, 2))
    netdev = 'mp'+token
    device = netdev+'nic'
    created = False
    fd = None
    connection = Monitor(monitor,expected_pid,expected_uid)
    try:
        listing = connection.command('info network')
        host_exists=(Path('/sys/class/net')/name).exists()
        if netdev in listing and not host_exists:
            # Removing a USB parent destroys macvtap, while QEMU retains the
            # old fd/backend. Rebind only this owned hotplug NIC; do not reboot
            # QEMU or disturb its management interface and other paths.
            connection.command('device_del '+device)
            deadline=time.monotonic()+5
            while device in connection.command('info qtree'):
                if time.monotonic()>=deadline:
                    raise TimeoutError('guest did not release the stale hotplug NIC')
                time.sleep(.1)
            connection.command('netdev_del '+netdev)
        if (Path('/sys/class/net')/name).exists():
            # Validate an existing owned macvtap rather than reuse any NIC
            # whose name happens to collide with the deterministic prefix.
            import json
            row = json.loads(subprocess.run(['ip', '-j', '-d', 'link', 'show', name],
                check=True, capture_output=True, text=True).stdout)[0]
            if row.get('linkinfo', {}).get('info_kind') != 'macvtap' or row.get('address') != mac:
                raise FileExistsError('owned macvtap name conflicts with another device')
            if int((Path('/sys/class/net')/name/'iflink').read_text())!=int((physical/'ifindex').read_text()):
                raise FileExistsError('owned macvtap belongs to another physical interface')
            if netdev in listing:
                return dict(interface=interface, macvtap=name, guest_mac=mac,
                            qemu_netdev=netdev,qemu_device=device,changed=False)
        else:
            subprocess.run(['ip', 'link', 'add', 'link', interface, 'name', name,
                'address', mac, 'type', 'macvtap', 'mode', 'bridge'], check=True)
            created = True
        subprocess.run(['ip', 'link', 'set', name, 'up'], check=True)
        index = int((Path('/sys/class/net')/name/'ifindex').read_text())
        node = Path('/dev')/('tap'+str(index))
        deadline = time.monotonic()+3
        while not node.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        fd = os.open(node, os.O_RDWR|os.O_CLOEXEC)
        connection.command('getfd '+netdev, fd)
        connection.command('netdev_add tap,id='+netdev+',fd='+netdev+',vhost=off')
        try:
            connection.command('device_add virtio-net-pci,id='+device+',netdev='+netdev+',mac='+mac)
        except BaseException:
            connection.command('netdev_del '+netdev)
            raise
        return dict(interface=interface, macvtap=name, guest_mac=mac,
                    qemu_netdev=netdev, qemu_device=device, changed=True)
    except BaseException:
        if created:
            subprocess.run(['ip', 'link', 'delete', name], capture_output=True)
        raise
    finally:
        if fd is not None:
            os.close(fd)
        connection.close()


def carrier(resource,up,monitor,expected_pid=None,expected_uid=0):
    device=resource['qemu_device']
    if not re.fullmatch(r'mp[0-9a-f]{10}nic',device):
        raise ValueError('not an owned QEMU interface')
    connection=Monitor(monitor,expected_pid,expected_uid)
    try:connection.command('set_link '+device+(' on' if up else ' off'))
    finally:connection.close()
