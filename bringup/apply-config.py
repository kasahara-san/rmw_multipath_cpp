#!/usr/bin/env python3
"""Apply this PC's part of node.json5 after it is saved.

Run as root by rmw-multipath-apply.service, which rmw-multipath-apply.path
starts whenever the file changes; `sudo ./multipath omr` (control PC) and
`sudo ./multipath omr-router` (robot) install both units.

  control PC  provision-omr-server.py --local: the OMR Server, discovery and
              the ROS network service of this PC.  Robots are not contacted;
              a robot whose enrollment would change (a new robot in peers)
              is reported: run `sudo ./multipath omr` for it.
  robot       provision-omr-router.py: the OMR Router of this robot.

The outcome is written to /var/lib/rmw-multipath-apply/status.json and shown
by `./multipath status`.  Nothing runs while the repository's programs differ
from the ones last run with sudo (after `git pull`): run the command again.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.config import ConfigError, load  # noqa: E402
from multipath import provision as p  # noqa: E402

SETTLE_SECONDS = 3


def settle(config):
    """Wait until the editor has finished writing (size and mtime stay put)."""
    previous = None
    for _ in range(40):
        try:
            info = config.stat()
            current = (info.st_mtime_ns, info.st_size)
        except FileNotFoundError:
            current = None
        if current is not None and current == previous:
            return True
        previous = current
        time.sleep(SETTLE_SECONDS)
    return previous is not None


def apply_once(config, role):
    """Apply CONFIG once; return the state recorded."""
    digest = p.file_sha256_or_none(config)
    status = p.read_apply_status() or {}
    if digest and status.get('config_sha256') == digest and status.get('state') in ('applied', 'invalid'):
        return status['state']
    command = 'sudo ./multipath omr' if role == 'server' else 'sudo ./multipath omr-router'
    try:
        expected = (p.APPLY_STATE / 'code.sha256').read_text().strip()
    except OSError:
        expected = None
    if p.code_digest() != expected:
        p.record_apply(config, 'blocked', 'the programs in the repository changed since they were last '
                       f'run with sudo (git pull?); run `{command}` to apply node.json5')
        return 'blocked'
    try:
        data = load(config)
    except ConfigError as error:
        p.record_apply(config, 'invalid', f'{config}: {error}')
        return 'invalid'
    if data['node']['role'] != role:
        p.record_apply(config, 'blocked', f'node.role changed to {data["node"]["role"]!r}; '
                       'run `./multipath setup` and the matching sudo command')
        return 'blocked'
    p.record_apply(config, 'applying')
    script = ['provision-omr-server.py', '--local'] if role == 'server' else ['provision-omr-router.py']
    environment = dict(os.environ, RMW_MULTIPATH_AUTO_APPLY='1')
    process = subprocess.Popen([sys.executable, ROOT / 'bringup' / script[0], *script[1:]],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, env=environment)
    lines = []
    for line in process.stdout:
        print(line, end='', flush=True)  # the journal of rmw-multipath-apply.service
        lines.append(line.rstrip())
    notes = [line[2:] for line in lines if line.startswith('! ')]
    if process.wait() == 0:
        # The provisioning script records 'applied' itself; keep its notes.
        return 'applied'
    tail = [line for line in lines if line.strip()][-6:]
    p.record_apply(config, 'failed', '\n'.join(tail) or f'exit status {process.returncode}', notes)
    return 'failed'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--role', choices=('server', 'router'), required=True)
    arguments = parser.parse_args()
    if os.geteuid():
        raise SystemExit('run as root (rmw-multipath-apply.service)')
    config = Path(os.environ['RMW_MULTIPATH_CONFIG_FILE'])
    # A save during a run is applied by the next pass (systemd does not queue
    # a second start of a running oneshot service).
    for _ in range(5):
        if not settle(config):
            p.record_apply(config, 'blocked', f'{config} does not exist')
            return
        before = p.file_sha256_or_none(config)
        apply_once(config, arguments.role)
        if p.file_sha256_or_none(config) == before:
            return


if __name__ == '__main__':
    main()
