#!/usr/bin/env python3
"""`./multipath verify`: check ROS 2 communication with every robot.

Runs on the control PC.  For each robot in node.json5 (or the ones named),
it starts tests/rmw_peer.py as a server on the robot over SSH
(peers[].ssh), runs the client here and reports Topic (reliable and best
effort, Transient Local), Service and Action results, one robot at a time.
Each side uses the ROS_DOMAIN_ID of its own node.json5, whatever this terminal has.

No root is needed.  SSH asks for a password once per robot if the robot has
no key for you.  Reports go to evidence/verify-<time>/ (git-ignored).
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath.config import ConfigError, find_config, load  # noqa: E402

# Prints the robot's own ROS_DOMAIN_ID, which may differ from this PC's.
OWN_DOMAIN = ("PYTHONPATH=control python3 -c 'from multipath.config import find_config, load; "
              "print(load(find_config(None))[\"node\"][\"ros_domain_id\"])'")


def ros(command, domain):
    return ['bash', '-c', f'source {shlex.quote(str(ROOT))}/bringup/activate-rmw.sh && '
                          f'export ROS_DOMAIN_ID={domain} && {command}']


def verify(peer, domain, out, control):
    ssh = peer.get('ssh')
    if not ssh:
        return {'status': 'SKIPPED', 'reason': 'node.json5 has no peers[].ssh for this robot'}
    target = f'{ssh["user"]}@{ssh["host"]}'
    options = ['-o', 'ControlMaster=auto', '-o', f'ControlPath={control}/%C', '-o', 'ControlPersist=60',
               '-o', 'ConnectTimeout=10']
    repository = ssh.get('repository', '~/rmw_multipath_cpp')
    repository = repository if repository.startswith('~') else shlex.quote(repository)
    remote_out = f'/tmp/rmw-multipath-verify-{os.getpid()}.json'

    def remote(command, check=True):
        return subprocess.run(['ssh', *options, target, command], text=True, capture_output=True, check=check)

    try:
        remote('true')
    except subprocess.CalledProcessError as error:
        return {'status': 'FAIL', 'reason': f'SSH to {target} failed: {error.stderr.strip()[-300:]}'}
    remote('pkill -f "rmw_pe[e]r.py server"', check=False)
    remote(f'cd {repository} && (nohup bash -c {shlex.quote(f"source bringup/activate-rmw.sh && domain=$({OWN_DOMAIN}) && export ROS_DOMAIN_ID=$domain && timeout 100 python3 tests/rmw_peer.py server --output {remote_out}")} '
           f'> /dev/null 2>&1 &)')
    time.sleep(6)
    report_file = out / f'{peer["id"]}.json'
    subprocess.run(ros(f'timeout 90 python3 {ROOT}/tests/rmw_peer.py client --output {report_file}', domain),
                   capture_output=True, text=True)
    remote('pkill -INT -f "rmw_pe[e]r.py server"', check=False)
    try:
        report = json.loads(report_file.read_text())
    except (OSError, ValueError):
        return {'status': 'FAIL', 'reason': 'the client wrote no report (is the Router running? ./multipath status)'}
    summary = {'status': report.get('status', 'FAIL')}
    for key in ('error', 'goal_accept_ms', 'cancel_ms', 'service_ms'):
        if key in report:
            summary[key] = report[key]
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     prog='multipath verify')
    parser.add_argument('robots', nargs='*', help='robot ids (default: every robot in node.json5)')
    parser.add_argument('--config', help='default: <repository>/config/node.json5')
    arguments = parser.parse_args()
    path = find_config(arguments.config)
    if path is None:
        raise SystemExit('no node configuration; run `./multipath setup` first')
    try:
        data = load(path)
    except ConfigError as error:
        raise SystemExit(f'{path}: {error}')
    if data['node']['role'] != 'server':
        raise SystemExit('run `./multipath verify` on the control PC')
    peers = [peer for peer in data['peers'] if not arguments.robots or peer['id'] in arguments.robots]
    unknown = set(arguments.robots) - {peer['id'] for peer in peers}
    if unknown or not peers:
        raise SystemExit(f'no such robot in node.json5: {", ".join(sorted(unknown)) or "(none paired)"}')
    communication = data['communication']
    if communication['unlisted'] != 'allow' and not any(
            str(rule.get('name', '')).startswith('/multipath_test') for rule in communication['rules']):
        raise SystemExit('node.json5 carries only the topics in communication.rules (unlisted: "deny"), so '
                         'the test topics /multipath_test/* cannot cross.  To verify, keep a copy of node.json5, '
                         'remove communication.rules on this PC and the robots (saving applies it), run '
                         'this again, then put the copies back.')
    domain = data['node']['ros_domain_id']
    if os.environ.get('ROS_DOMAIN_ID', '') not in ('', str(domain)):
        print(f'note: this terminal has ROS_DOMAIN_ID={os.environ["ROS_DOMAIN_ID"]}, but node.json5 connects '
              f'{domain}. ROS commands typed here do not reach the robots; open a new terminal.', flush=True)
    out = ROOT / 'evidence' / time.strftime('verify-%Y%m%d-%H%M%S')
    out.mkdir(parents=True)
    results = {}
    with tempfile.TemporaryDirectory(prefix='rmw-verify-ssh-') as control:
        for peer in peers:
            print(f'== {peer["id"]}: Topic / Service / Action', flush=True)
            results[peer['id']] = verify(peer, domain, out, control)
            print(f'   {results[peer["id"]]["status"]}', flush=True)
    status = 'PASS' if all(r['status'] == 'PASS' for r in results.values()) else 'FAIL'
    (out / 'report.json').write_text(json.dumps({'status': status, 'robots': results}, indent=2) + '\n')
    print(json.dumps({'status': status, 'robots': results, 'report': str(out / 'report.json')}, indent=2))
    return 0 if status == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
