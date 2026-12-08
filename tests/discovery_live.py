#!/usr/bin/env python3
"""Real Zenoh multicast/TLS test; can act as a peer while the other CPU builds."""
import argparse
import json
from pathlib import Path
import signal
import sys
import time
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'control'))
from multipath.peer_discovery import Discovery


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--settings', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--server-only', action='store_true')
    parser.add_argument('--minimum-physical-paths', type=int, default=1)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    discovery = Discovery(json.loads(args.settings.read_text()), args.output)
    stop = False
    def interrupted(*_):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        discovery.start_server()
        deadline = time.monotonic()+args.seconds
        while not stop and time.monotonic() < deadline:
            if args.server_only:
                discovery.responder(discovery.interfaces())
                time.sleep(.5)
            else:
                status = discovery.tick()
                (args.output/'status.json').write_text(json.dumps(status, indent=2))
                paths = [p for p in status['paths'] if p['state'] == 'AUTHENTICATED_BIDIRECTIONAL']
                physical = {(p['local']['physical_id'], p['remote']['physical_id']) for p in paths}
                if len(physical) >= args.minimum_physical_paths:
                    assert any(c['provenance'] == 'official_zenoh_scouting' for c in status['candidates']), 'no actual HELLO'
                    # An authenticated connection is still rejected when the
                    # Scout ZID claims a different certificate-bound peer.
                    sample = paths[0]
                    try:
                        discovery.probe(sample['local'], sample['remote_address'], sample['port'], expected_zid='1')
                    except PermissionError:
                        pass
                    else:
                        raise AssertionError('spoofed HELLO ZID was accepted')
                    report = dict(status='PASS', physical_paths=len(physical), detail=status,
                        scope='Official multicast HELLO and mTLS nonce request/reply, source+NIC bound on actual interfaces. Certificate SAN URI authenticates persistent PeerID; wrong ZID rejected. VPN data transfer is a separate test.')
                    (args.output/'report.json').write_text(json.dumps(report, indent=2))
                    print(json.dumps(dict(status='PASS', physical_paths=len(physical))))
                    return 0
        if not args.server_only:
            report = dict(status='FAIL', error='required authenticated physical paths not discovered', detail=discovery.status())
            (args.output/'report.json').write_text(json.dumps(report, indent=2))
            print(json.dumps(report))
            return 1
        return 0
    finally:
        discovery.close()


if __name__ == '__main__':
    raise SystemExit(main())
