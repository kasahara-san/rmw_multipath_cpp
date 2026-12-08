"""Failure-injection checks for the root route ownership transaction."""
import json
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'control'))
from multipath.peer_network import PeerNetwork


class Kernel:
    def __init__(self, routes=(), fail=False):
        self.routes = list(routes); self.fail = fail

    def leader(self):
        return 12, 500

    def ns(self, leader, *argv):
        assert leader == 12
        if argv[:2] == ('ip', '-j'):
            return json.dumps(self.routes)
        assert argv[:2] == ('ip', 'route')
        address = argv[3].split('/')[0]
        self.routes = [r for r in self.routes if r['dst'] != address]
        if argv[2] == 'replace':
            self.routes.append(dict(dst=address, dev=argv[5], prefsrc=argv[7], protocol=187))
        if self.fail:
            self.fail = False
            raise RuntimeError('crash after the first successful kernel mutation')
        return ''


def worker(tmp_path, kernel):
    result = PeerNetwork.__new__(PeerNetwork)
    result.l2 = kernel; result.route_file = tmp_path/'routes.json'
    result.routes = json.loads(result.route_file.read_text()) if result.route_file.exists() else {}
    return result


def test_restart_recovers_route_created_before_final_commit(tmp_path):
    kernel = Kernel(fail=True); obj = worker(tmp_path, kernel)
    selection = [dict(remote_address='169.254.3.4', local_interface='mp1', local_address='169.254.2.3')]
    with pytest.raises(RuntimeError, match='crash'):
        obj.server_routes(selection)
    restarted = worker(tmp_path, kernel)
    restarted.server_routes(selection)
    assert len(kernel.routes) == 1 and kernel.routes[0]['dev'] == 'mp1'
    restarted.server_routes([])
    assert not kernel.routes


def test_foreign_route_is_never_replaced_even_with_our_protocol_number(tmp_path):
    kernel = Kernel([dict(dst='169.254.3.4', dev='other0', prefsrc='169.254.9.8', protocol=187)])
    obj = worker(tmp_path, kernel)
    with pytest.raises(PermissionError):
        obj.server_routes([dict(remote_address='169.254.3.4', local_interface='mp1', local_address='169.254.2.3')])
    assert kernel.routes[0]['dev'] == 'other0'
