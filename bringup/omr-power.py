#!/usr/bin/env python3
"""Stop or start what `sudo ./multipath omr` runs on this PC.

  sudo ./multipath omr-stop     stop the OMR container (control PC) or VM
                                (robot PC) and every root service around it
  sudo ./multipath omr-start    start them again

Nothing is uninstalled or disabled: the settings, keys and the container or
VM stay, and the services also start again when the PC boots.  Only this PC
is affected.  The Router of the ROS user is separate (`./multipath stop`).
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath import provision as p  # noqa: E402

# Stopped in this order.  Units within one group are stopped together, so
# systemd applies their own ordering, as it does when the PC shuts down.
GROUPS = (
    # The watch could provision again, and these services restart others.
    ('rmw-multipath-apply.path', 'rmw-multipath-apply.service'),
    ('rmw-multipath-omr.service', 'multipath-backend-*.service', 'multipath-peer-network.service'),
    # They recreate links and addresses inside the container or the VM.
    ('multipath-server-l2.service', 'multipath-omr-links.service'),
    # Transient units of multipath-server-l2; they outlive it.
    ('multipath-server-autoip-*.service',),
    ('multipath-mqvpn-auto-server*.service', 'multipath-ss-auto-server.service',
     'systemd-nspawn@rmw-omr-server.service', 'rmw-multipath-omr-server-network.service',
     'rmw-multipath-omr-router.service', 'rmw-multipath-omr-router-network.service',
     'multipath-addresses.service'),
)
# Started by their owner, never directly.
NOT_STARTED = ('rmw-multipath-apply.service', 'multipath-server-autoip-')


def systemctl(*argv):
    return subprocess.run(['systemctl', *argv], capture_output=True, text=True)


def names(pattern):
    """Units on this PC that match PATTERN (a plain name is returned when it exists)."""
    if '*' not in pattern:
        state = systemctl('show', '-p', 'LoadState', '--value', pattern).stdout.strip()
        return [pattern] if state == 'loaded' else []
    found = set()
    for command in (('list-unit-files',), ('list-units', '--all')):
        listing = systemctl(*command, '--no-legend', '--plain', pattern).stdout
        found |= {line.split()[0] for line in listing.splitlines() if line.split()}
    return sorted(found)


def running(unit):
    return systemctl('show', '-p', 'ActiveState', '--value', unit).stdout.strip() not in ('inactive', 'failed', '')


def stop():
    present = False
    for group in GROUPS:
        units = [unit for pattern in group for unit in names(pattern)]
        present |= bool(units)
        units = [unit for unit in units if running(unit)]
        if not units:
            continue
        print('- stopping', ' '.join(units), flush=True)
        result = systemctl('stop', *units)
        if result.returncode:
            print(result.stderr.strip(), file=sys.stderr)
    if not present:
        raise SystemExit('nothing to stop: `sudo ./multipath omr` has not set up this PC')
    left = [unit for group in GROUPS for pattern in group for unit in names(pattern) if running(unit)]
    if left:
        raise SystemExit('ERROR: still running: ' + ' '.join(left))
    print('OMR is stopped on this PC. It starts again with `sudo ./multipath omr-start` or when the PC boots.')


def start(wait=60):
    # A unit that `multipath omr` retired is disabled; leave it stopped.
    units = [unit for group in reversed(GROUPS) for pattern in group for unit in names(pattern)
             if not unit.startswith(NOT_STARTED) and systemctl('is-enabled', '--quiet', unit).returncode == 0]
    if not units:
        raise SystemExit('nothing to start: set up OMR first (control PC: sudo ./multipath omr)')
    print('+ starting', ' '.join(units), flush=True)
    result = systemctl('start', *units)
    if result.returncode:
        print(result.stderr.strip(), file=sys.stderr)
    # Some services retry until the container or the VM has booted.
    deadline = time.monotonic() + wait
    while True:
        down = [unit for unit in units if systemctl('is-active', '--quiet', unit).returncode]
        if not down:
            break
        if time.monotonic() > deadline:
            raise SystemExit('ERROR: not running: ' + ' '.join(down) + '\n  see: systemctl status ' + down[0])
        time.sleep(1)
    print('OMR services are running on this PC. The links need a moment; check with `./multipath status`.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('stop', 'start'))
    action = parser.parse_args().action
    if os.geteuid():
        raise SystemExit(f'run with sudo: sudo ./multipath omr-{action}')
    p.exclusive()  # never interrupt a provisioning run halfway
    stop() if action == 'stop' else start()


if __name__ == '__main__':
    main()
