#!/usr/bin/env python3
"""Real delegated IPC and kernel application-route transaction, no VPN mock."""
import argparse
import json
from pathlib import Path
import socket
import subprocess


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--socket', required=True)
    p.add_argument('--application-address', required=True)
    p.add_argument('--expected-interface', required=True)
    p.add_argument('--port', type=int, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    report = dict(status='FAIL', scope='Actual privileged IPC, application routing and release. No ROS or payload-delivery claim.')

    def rpc(value):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(25)
            s.connect(a.socket)
            s.sendall(json.dumps(value).encode()+b'\n')
            s.shutdown(socket.SHUT_WR)
            raw = b''
            while True:
                b = s.recv(65536)
                if not b:
                    break
                raw += b
            return json.loads(raw)

    def route():
        r = subprocess.run(['ip', '-j', 'route', 'get', a.application_address],
                           capture_output=True, text=True, timeout=5)
        return dict(returncode=r.returncode, stdout=r.stdout, stderr=r.stderr)

    report['before_route'] = route()
    try:
        request = dict(operation='apply', mode='mpquic', site='control', network={},
            classes=dict(probe=dict(priority=1, reliability='reliable', dscp=46, port=a.port)))
        report['apply'] = rpc(request)
        assert report['apply']['ok'], report['apply']
        report['active'] = rpc(dict(operation='status'))
        assert report['active']['active']['state'] in ('WAITING_FOR_PATHS', 'WAITING_FOR_VPN', 'APPLICATION_ROUTES_APPLIED'), report['active']
        report['applied_route'] = route()
        rows = json.loads(report['applied_route']['stdout'])
        assert rows[0]['dev'] == a.expected_interface, rows
        # An unchanged request must preserve the VPN/application lifecycle.
        report['reapply'] = rpc(request)
        assert report['reapply']['ok'] and report['reapply']['backend_restarted'] is False
        report['status'] = 'PASS'
    except Exception as error:
        report['error'] = type(error).__name__+': '+str(error)
    finally:
        try:
            report['release'] = rpc(dict(operation='release'))
            assert report['release']['ok'], report['release']
            report['after_route'] = route()
            assert report['after_route']['returncode'] == report['before_route']['returncode']
            assert report['after_route']['stdout'] == report['before_route']['stdout']
        except Exception as error:
            report['status'] = 'FAIL'
            report['cleanup_error'] = str(error)
    (a.output/'report.json').write_text(json.dumps(report, indent=2)+'\n')
    print(report['status'], report.get('error', ''), report.get('cleanup_error', ''))
    return report['status'] != 'PASS'


if __name__ == '__main__':
    raise SystemExit(main())
