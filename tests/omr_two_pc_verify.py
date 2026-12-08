#!/usr/bin/env python3
"""Two-PC verification through OpenMPTCProuter, run from the control PC.

Runs on the CONTROL PC (OMR Server side).  The robot PC is driven over SSH.

  1. functional: Topic / Transient Local / Best Effort / Service / Action,
     plus the filtering checks (tests/rmw_peer.py --require-filtering)
  2. load: tests/omr_class_load.py on all three classes, while both data NICs
     are captured (headers only) to measure per-path bytes and DSCP
  3. OMR observations: MQVPN per-path counters and MPTCP join counters
     before/after, read from the root services' status files

Root is needed only for tcpdump and the container counters (sudo -n).
The report is written to evidence/omr-verify-<time>/report.json.
"""
import argparse
import collections
import json
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DSCP_NAMES = {46: 'EF(46)', 26: 'AF31(26)', 0: 'BE(0)'}


def sh(argv, **kwargs):
    return subprocess.run(argv, check=True, capture_output=True, text=True, **kwargs).stdout


def ssh(args, command, check=True):
    argv = ['ssh', '-o', 'BatchMode=yes']
    if args.identity:
        argv += ['-i', args.identity]
    argv += [args.robot, command]
    return subprocess.run(argv, capture_output=True, text=True, check=check).stdout


def ros(command, domain):
    return ['bash', '-c', f'source {ROOT}/bringup/activate-rmw.sh; export ROS_DOMAIN_ID={domain}; {command}']


def remote_ros(args, command):
    return (f'cd {shlex.quote(args.robot_project)} && source bringup/activate-rmw.sh && '
            f'export ROS_DOMAIN_ID={args.robot_domain} && {command}')


def peer_status():
    data = json.loads(sh(['sudo', '-n', 'cat', '/run/multipath-peer-network/status.json']))
    value = (data.get('shared_mqvpn') or {}).get('value') or {}
    clients = (value.get('get_status') or {}).get('clients', [])
    paths = {}
    for client in clients:
        for path in client.get('paths', []):
            paths[path['path_id']] = {k: path.get(k) for k in ('state_label', 'srtt_ms', 'bytes_tx', 'bytes_rx', 'pkt_lost')}
    return {'selected_paths': [(r['local_interface'], r['local_address'], r['remote_address'])
                               for r in data.get('selected_paths', [])],
            'mpquic_clients': len(clients), 'mpquic_paths': paths}


def mptcp_counters():
    leader = sh(['machinectl', 'show', 'rmw-omr-server', '-p', 'Leader', '--value']).strip()
    text = sh(['sudo', '-n', 'nsenter', '-t', leader, '-n', '--', 'nstat', '-az'])
    wanted = ('MPTcpExtMPJoinSynRx', 'MPTcpExtMPJoinAckRx', 'MPTcpExtMPCapableSYNRX', 'MPTcpExtAddAddrTx')
    return {row.split()[0]: int(row.split()[1]) for row in text.splitlines()
            if row.split() and row.split()[0] in wanted}


def read_pcap(path):
    """Return (dscp, protocol, port, ip_bytes) for IPv4 frames in an Ethernet pcap."""
    rows = []
    data = Path(path).read_bytes()
    if len(data) < 24:
        return rows
    endian = '<' if data[:4] == b'\xd4\xc3\xb2\xa1' else '>'
    offset = 24
    while offset + 16 <= len(data):
        _, _, captured, _ = struct.unpack(endian + 'IIII', data[offset:offset + 16])
        frame = data[offset + 16:offset + 16 + captured]
        offset += 16 + captured
        if len(frame) < 34 or frame[12:14] != b'\x08\x00':
            continue
        ip = frame[14:]
        header = (ip[0] & 15) * 4
        total = struct.unpack('!H', ip[2:4])[0]
        protocol = ip[9]
        if len(ip) < header + 4:
            continue
        sport, dport = struct.unpack('!HH', ip[header:header + 4])
        known = [p for p in (57005, 65281) if p in (sport, dport)]
        port = known[0] if known else min(sport, dport)
        # The capture is on the control PC (OMR Server): the server port is
        # the source of control->robot packets.
        direction = 'control_to_robot' if sport == port else 'robot_to_control'
        rows.append((ip[1] >> 2, 'udp' if protocol == 17 else 'tcp' if protocol == 6 else str(protocol),
                     port, total, direction))
    return rows


def summarize(rows):
    result = collections.defaultdict(lambda: {'packets': 0, 'ip_bytes': 0, 'dscp_bytes': collections.defaultdict(collections.Counter)})
    for dscp, protocol, port, size, direction in rows:
        name = 'mpquic_udp57005' if port == 57005 else 'mptcp_tcp65281' if port == 65281 else f'{protocol}{port}'
        result[name]['packets'] += 1
        result[name]['ip_bytes'] += size
        result[name]['dscp_bytes'][direction][DSCP_NAMES.get(dscp, str(dscp))] += size
    return {k: dict(v, dscp_bytes={d: dict(c) for d, c in v['dscp_bytes'].items()}) for k, v in result.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--robot', default='common@192.168.11.41')
    parser.add_argument('--identity', default=str(Path.home() / '.ssh/multipath_verification'))
    parser.add_argument('--robot-project', default='rmw_multipath_cpp', help='path of this repository on the robot PC, relative to its home')
    parser.add_argument('--interfaces', nargs='+', default=['wlx020000000a01', 'wlx020000000a02'])
    parser.add_argument('--domain', type=int, default=10, help='ROS_DOMAIN_ID on this PC')
    parser.add_argument('--robot-domain', type=int, default=0)
    parser.add_argument('--duration', type=float, default=30)
    parser.add_argument('--rate', type=float, default=10)
    parser.add_argument('--size', type=int, default=500)
    parser.add_argument('--skip-functional', action='store_true')
    args = parser.parse_args()
    if not os.access(args.identity, os.R_OK):
        args.identity = None
    stamp = time.strftime('%Y%m%d-%H%M%S')
    out = ROOT / 'evidence' / f'omr-verify-{stamp}'
    out.mkdir(parents=True)
    remote_out = f'evidence/omr-verify-{stamp}'
    report = {'started_at': time.time(), 'control_interfaces': args.interfaces}
    report['omr_before'] = peer_status()
    report['mptcp_before'] = mptcp_counters()

    if not args.skip_functional:
        ssh(args, 'pkill -f rmw_pe[e]r.py', check=False)
        ssh(args, remote_ros(args, f'mkdir -p {remote_out}; (nohup timeout 120 python3 tests/rmw_peer.py server '
                                   f'--output {remote_out}/functional-server.json > {remote_out}/functional-server.log 2>&1 &)'))
        time.sleep(6)
        subprocess.run(ros(f'timeout 90 python3 {ROOT}/tests/rmw_peer.py client --require-filtering '
                           f'--output {out}/functional-client.json', args.domain),
                       capture_output=True, text=True)
        ssh(args, 'pkill -f rmw_pe[e]r.py', check=False)
        report['functional'] = json.loads((out / 'functional-client.json').read_text())

    captures = []
    for interface in args.interfaces:
        target = out / f'{interface}.pcap'
        captures.append(subprocess.Popen(['sudo', '-n', 'tcpdump', '-i', interface, '-s', '96', '-nn',
                                          '-w', str(target), 'udp port 57005 or tcp port 65281'],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    time.sleep(2)
    publish_seconds = args.duration + 20
    ssh(args, remote_ros(args, f'mkdir -p {remote_out}; (nohup timeout {publish_seconds + 10} python3 tests/omr_class_load.py '
                               f'publish --duration {publish_seconds} --rate {args.rate} --size {args.size} '
                               f'--output {remote_out}/load-publish.json > {remote_out}/load-publish.log 2>&1 &)'))
    time.sleep(3)
    subprocess.run(ros(f'timeout {args.duration + 40} python3 {ROOT}/tests/omr_class_load.py receive '
                       f'--duration {args.duration} --output {out}/load-receive.json', args.domain),
                   capture_output=True, text=True)
    for process in captures:
        subprocess.run(['sudo', '-n', 'kill', '-INT', str(process.pid)])
    subprocess.run(['sudo', '-n', 'pkill', '-INT', '-f', f'tcpdump -i .* -w {out}'], capture_output=True)
    for process in captures:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
    subprocess.run(['sudo', '-n', 'chown', f'{os.getuid()}:{os.getgid()}', *[str(p) for p in out.glob('*.pcap')]])
    report['load'] = json.loads((out / 'load-receive.json').read_text())
    report['per_interface'] = {i: summarize(read_pcap(out / f'{i}.pcap')) for i in args.interfaces}
    report['omr_after'] = peer_status()
    report['mptcp_after'] = mptcp_counters()
    report['mptcp_join_delta'] = {k: report['mptcp_after'].get(k, 0) - report['mptcp_before'].get(k, 0)
                                  for k in report['mptcp_after']}

    used = {i: {k: v['ip_bytes'] for k, v in rows.items()} for i, rows in report['per_interface'].items()}
    load = report['load']
    checks = {
        'functional_pass': report.get('functional', {}).get('status') == 'PASS' if not args.skip_functional else None,
        'history_received': load.get('history_mptcp', {}).get('received', 0) > 0,
        'state_received': load.get('state_mpquic', {}).get('received', 0) > 0,
        'command_service_calls': (load.get('command_service') or {}).get('calls', 0) > 0,
        'unlisted_topic_blocked': load.get('secret_unlisted', {}).get('received', 1) == 0,
        'mpquic_on_every_interface': all(v.get('mpquic_udp57005', 0) > 0 for v in used.values()),
        'mptcp_on_every_interface': all(v.get('mptcp_tcp65281', 0) > 0 for v in used.values()),
        'dscp_ef_present': any('EF(46)' in c for rows in report['per_interface'].values()
                               for r in rows.values() for c in r.get('dscp_bytes', {}).values()),
        'dscp_af31_present': any('AF31(26)' in c for rows in report['per_interface'].values()
                                 for r in rows.values() for c in r.get('dscp_bytes', {}).values()),
    }
    report['checks'] = checks
    report['status'] = 'PASS' if all(v for v in checks.values() if v is not None) else 'FAIL'
    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'report': str(out / 'report.json'), 'status': report['status'], 'checks': checks,
                      'bytes_per_interface': used}, indent=2))
    return 0 if report['status'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
