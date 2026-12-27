import json
from pathlib import Path

from multipath.config import load
from multipath.launcher import (_expected_wan_endpoints, _missing_wan_endpoints,
                                _native_client_generation, _path_count,
                                _process_wan_endpoints, _published_path_count,
                                _inventory_wan_endpoints, _wan_peer_generation,
                                _recovery_monitor,
                                _tunnel_generation, _tunnel_generation_absent)
from multipath.router import generate


def status(paths, *, expires=10**12):
    return {"peers": {"peer": {"ok": True, "active": {
        "authenticated_candidates": [
            {"expires_at": expires, "local_interface": f"eth{index}"}
            for index in range(paths)
        ]
    }}}}


def generation_status(process):
    value = status(2)
    value["peers"]["peer"]["active"]["routing"] = {"tunnel_generation": {
        "ifindex": 9, "ipv4": ["10.0.0.2"], "connections": [process]}}
    return value


def absent_generation_status(process):
    value = generation_status(process)
    value["peers"]["peer"]["active"]["routing"]["tunnel_generation"].update(
        ifindex=0, ipv4=[])
    return value


def server_status(clients, paths=2):
    value = status(paths)
    value["peers"]["peer"]["active"]["native_mpquic"] = {
        "status": "FRESH", "clients": clients, "active_paths": clients * 2}
    return value


def test_path_count_distinguishes_unknown_empty_and_fresh():
    assert _path_count({}) is None
    assert _path_count({"peers": {"peer": {"ok": False}}}) is None
    assert _path_count(status(0)) == 0
    assert _path_count(status(2)) == 2
    assert _path_count(status(1, expires=1)) == 0
    assert _tunnel_generation(status(1)) is None
    assert _tunnel_generation(generation_status("process-1")) == (
        ("peer", 9, ("10.0.0.2",), ("process-1",)),)
    assert not _tunnel_generation_absent(_tunnel_generation(generation_status("process-1")))
    assert _tunnel_generation_absent(_tunnel_generation(absent_generation_status("process-1")))
    assert _native_client_generation(status(2)) is None
    assert _native_client_generation(server_status(1)) == (("peer", 1),)


def test_published_path_count_requires_a_fresh_explicit_selection(tmp_path):
    publication = tmp_path / "status.json"
    assert _published_path_count(publication, now=100) is None
    publication.write_text(json.dumps({"acquired_at": 95, "ttl_seconds": 8,
                                       "selected_paths": []}))
    assert _published_path_count(publication, now=100) == 0
    publication.write_text(json.dumps({"acquired_at": 95, "ttl_seconds": 8,
                                       "selected_paths": [{}, {}]}))
    assert _published_path_count(publication, now=100) == 2
    assert _published_path_count(publication, now=104) is None


def test_router_control_socket_is_private_to_router(tmp_path):
    configuration = load(Path(__file__).parents[1] / "tests/fixtures/minimal.json5")
    manifest = generate(configuration, tmp_path)
    key = "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET"
    assert key not in manifest["environment"]
    assert key in manifest["router_environment"]
    assert key not in Path(manifest["files"]["env.bash"]).read_text()


def test_expected_wan_endpoints_and_owned_socket_detection(tmp_path, monkeypatch):
    router = tmp_path / "router.json5"
    router.write_text(json.dumps({"connect": {"endpoints": [
        "tcp/10.0.0.1:28000?prio=1", "udp/10.0.0.1:28002#dscp=1",
        "unixsock-stream/tmp/router.sock"]}}))
    manifest = {"files": {"router.json5": str(router)}}
    assert _expected_wan_endpoints(manifest) == {
        ("tcp", 28000), ("udp", 28002)}
    monkeypatch.setattr("multipath.launcher._process_wan_endpoints",
                        lambda _pid: frozenset({("tcp", 28000)}))
    class Router:
        pid = 42
    assert _missing_wan_endpoints(Router(), manifest) == {("udp", 28002)}
    assert _process_wan_endpoints(2 ** 30) == frozenset()


def test_router_inventory_is_authoritative_for_missing_udp(tmp_path, monkeypatch):
    router = tmp_path / "router.json5"
    router.write_text(json.dumps({"connect": {"endpoints": [
        "tcp/10.0.0.1:28002?prio=4", "udp/10.0.0.1:28002?prio=4"]}}))
    manifest = {"files": {"router.json5": str(router)}}
    monkeypatch.setattr("multipath.launcher._router_link_inventory", lambda _path: [
        {"source": "tcp/10.0.0.2:1000", "destination": "tcp/10.0.0.1:28002"},
        {"source": "unixsock-stream/tmp/a", "destination": "unixsock-stream/tmp/b"},
    ])
    assert _inventory_wan_endpoints("/router.control") == {
        ("tcp", 1000), ("tcp", 28002)}
    class Router:
        pid = 42
    assert _missing_wan_endpoints(Router(), manifest, "/router.control") == {
        ("udp", 28002)}


def test_wan_peer_generation_uses_native_locator_pairs(monkeypatch):
    monkeypatch.setattr("multipath.launcher._router_link_inventory", lambda _path: [
        {"source": "unixsock-stream/tmp/a", "destination": "unixsock-stream/tmp/b"},
        {"source": "tcp/10.0.0.1:28000", "destination": "tcp/10.0.0.2:41000"},
        {"source": "udp/10.0.0.1:28002", "destination": "udp/10.0.0.2:42000"},
    ])
    assert _wan_peer_generation("/router.control") == (
        ("tcp/10.0.0.1:28000", "tcp/10.0.0.2:41000"),
        ("udp/10.0.0.1:28002", "udp/10.0.0.2:42000"),
    )


def test_connector_keeps_reconnect_owner_on_server_after_complete_outage(monkeypatch):
    observations = iter([status(2), status(0), status(0), status(1), status(2)])
    reconnects = []
    publications = []

    monkeypatch.setattr("multipath.launcher._request", lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))

    class Router:
        @staticmethod
        def poll():
            return None

    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 5

    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert [row["state"] for row in publications] == [
        "WAITING_FOR_PATHS", "WAN_CONNECTOR_PATHS_RESTORED"]
    assert publications[-1]["ROS_nodes_restarted"] is False


def test_listener_keeps_acceptor_alive_after_confirmed_complete_outage(monkeypatch):
    observations = iter([status(2), status(0), status(0), status(1), status(2)])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints", lambda _manifest: set())
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 5
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert [row["state"] for row in publications] == [
        "WAITING_FOR_PATHS", "WAN_LISTENER_WAITING_FOR_CLIENT_REPLACEMENT"]


def test_local_path_publication_drives_recovery_while_omr_rpc_fails(monkeypatch):
    path_counts = iter([2, 0, 0, 1, 2])
    reconnects = []
    publications = []
    def unavailable(*_args, **_kwargs):
        raise TimeoutError("OMR status unavailable during underlay outage")
    monkeypatch.setattr("multipath.launcher._request", unavailable)
    monkeypatch.setattr("multipath.launcher._published_path_count",
                        lambda: next(path_counts))
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 5
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert [row["state"] for row in publications] == [
        "WAITING_FOR_PATHS", "WAN_CONNECTOR_PATHS_RESTORED"]


def test_monitor_reconnects_after_native_vpn_process_generation_change(monkeypatch):
    observations = iter([generation_status("process-1"), generation_status("process-1"),
                         generation_status("process-2"), generation_status("process-2")])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request", lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))

    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 4

    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == ["/router.control"]
    assert publications[-1]["state"] == "VPN_PROCESS_LINKS_RECONNECTED"
    assert publications[-1]["before_generation"] != publications[-1]["after_generation"]


def test_monitor_preserves_complete_links_across_process_generation_change(monkeypatch):
    observations = iter([generation_status("process-1"), generation_status("process-1"),
                         generation_status("process-2"), generation_status("process-2")])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints", lambda *_args: set())
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 4
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert publications[-1]["state"] == "VPN_PROCESS_LINKS_PRESERVED"
    assert publications[-1]["scheduled_links"] == 0


def test_connector_preserves_links_when_native_tun_returns(monkeypatch):
    observations = iter([generation_status("process-1"),
                         absent_generation_status("process-1"),
                         absent_generation_status("process-1"),
                         generation_status("process-1"),
                         generation_status("process-1")])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints", lambda *_args: set())
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 5
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert publications[-1]["state"] == "VPN_TUNNEL_LINKS_PRESERVED"
    assert publications[-1]["scheduled_links"] == 0


def test_connector_retries_configured_endpoints_when_tun_returns_without_links(monkeypatch):
    observations = iter([generation_status("process-1"),
                         absent_generation_status("process-1"),
                         absent_generation_status("process-1"),
                         generation_status("process-1"),
                         generation_status("process-1")])
    retries = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000), ("udp", 28002)})
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints",
                        lambda *_args: {("tcp", 28000), ("udp", 28002)})
    monkeypatch.setattr("multipath.launcher._retry_wan_endpoints",
                        lambda path: retries.append(path) or 2)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 5
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert retries == ["/router.control"]
    assert publications[-1]["state"] == "VPN_WAN_ENDPOINTS_RETRIED"
    assert publications[-1]["scheduled_links"] == 2


def test_monitor_retries_generation_recovery_when_router_has_no_wan_transport(monkeypatch):
    observations = iter([generation_status("process-1"),
                         generation_status("process-2"),
                         generation_status("process-2"),
                         generation_status("process-2")])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints",
                        lambda _manifest: {("tcp", 28000)})
    def reconnect(path):
        reconnects.append(path)
        if len(reconnects) == 1:
            raise RuntimeError("Router has no WAN peer transport to reconnect yet")
        return 3
    monkeypatch.setattr("multipath.launcher._reconnect_wan", reconnect)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 4
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == ["/router.control", "/router.control"]
    assert [row["state"] for row in publications] == [
        "VPN_PROCESS_RECOVERY_RETRY", "VPN_PROCESS_LINKS_RECONNECTED"]


def test_server_monitor_observes_native_client_change_without_closing_listener(monkeypatch):
    observations = iter([server_status(1), server_status(1),
                         server_status(2), server_status(2)])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request", lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 3)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 4
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert publications[-1]["state"] == "VPN_SERVER_CLIENT_GENERATION_OBSERVED"
    assert publications[-1]["scheduled_links"] == 0


def test_server_rebuilds_peer_once_replacement_client_arrives_after_outage(monkeypatch):
    observations = iter([server_status(1, 2), server_status(1, 0), server_status(1, 0),
                         server_status(1, 1), server_status(1, 2),
                         server_status(2, 2), server_status(2, 2)])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints", lambda _manifest: set())
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 7
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == ["/router.control"]
    assert [row["state"] for row in publications] == [
        "WAITING_FOR_PATHS", "WAN_LISTENER_WAITING_FOR_CLIENT_REPLACEMENT",
        "VPN_SERVER_LINKS_RECONNECTED"]


def test_server_detects_one_for_one_peer_replacement_from_router_links(monkeypatch):
    observations = iter([server_status(1), server_status(1), server_status(1)])
    generations = iter([(("tcp/local:28000", "tcp/peer:40000"),),
                        (("tcp/local:28000", "tcp/peer:41000"),),
                        (("tcp/local:28000", "tcp/peer:41000"),)])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints", lambda _manifest: set())
    monkeypatch.setattr("multipath.launcher._wan_peer_generation",
                        lambda _path: next(generations))
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 3
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == ["/router.control"]
    assert publications[-1]["state"] == "VPN_SERVER_PEER_REPLACED"
    assert publications[-1]["router_restarted"] is False


def test_server_ignores_connector_redialling_one_class_lane(monkeypatch):
    """A partial locator change is the Router's own lane repair, not a new client."""
    observations = iter([server_status(1), server_status(1), server_status(1)])
    kept = ("tcp/local:28000", "tcp/peer:40000")
    generations = iter([(kept, ("tcp/local:28001", "tcp/peer:40001")),
                        (kept, ("tcp/local:28001", "tcp/peer:41001")),
                        (kept, ("tcp/local:28001", "tcp/peer:41001"))])
    reconnects = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints", lambda _manifest: set())
    monkeypatch.setattr("multipath.launcher._wan_peer_generation",
                        lambda _path: next(generations))
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 3
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == []
    assert not any(p.get("state") == "VPN_SERVER_PEER_REPLACED" for p in publications)


def test_monitor_retries_omr_apply_without_blocking_local_router(monkeypatch, tmp_path):
    omr = tmp_path / "omr.json"
    omr.write_text(json.dumps({"schema_version": 1, "node_id": "a"}))
    requests = []
    publications = []
    def request(_path, operation, value, **_kwargs):
        requests.append((operation, value))
        if operation == "apply":
            return {"state": "DEGRADED", "peers": {}}
        return {"peers": {}}
    monkeypatch.setattr("multipath.launcher._request", request)
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    monkeypatch.setattr("multipath.launcher.runtime_directory", lambda: tmp_path)
    monkeypatch.setattr("multipath.launcher._write", lambda *_args, **_kwargs: None)
    (tmp_path.parent / "default.json").write_text(json.dumps({"router_pid": 1}))
    class Router:
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 1
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "files": {"omr.json": str(omr)},
                "router_environment": {"RMW_MULTIPATH_ROUTER_CONTROL_SOCKET":
                                       "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop(), network_applied=False)
    assert requests[0] == ("apply", {"schema_version": 1, "node_id": "a"})
    assert [row[0] for row in requests] == ["apply", "status"]
    assert publications[-1]["state"] == "NETWORK_APPLIED"


def test_monitor_repairs_a_missing_class_link_without_restarting_router(monkeypatch):
    reconnects = []
    publications = []
    observations = iter([status(2), status(2)])
    clock = [0.0]
    def monotonic():
        clock[0] += 10.0
        return clock[0]
    monkeypatch.setattr("multipath.launcher.time.monotonic", monotonic)
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints",
                        lambda *_args: {("tcp", 28001)})
    monkeypatch.setattr("multipath.launcher._reconnect_class",
                        lambda path, port: reconnects.append((path, port)) or 1)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 2
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "files": {"router.json5": "/router.json5"},
                "router_environment": {"RMW_MULTIPATH_ROUTER_CONTROL_SOCKET":
                                       "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == [("/router.control", 28001)]
    assert publications[-1]["state"] == "WAN_CLASS_LINKS_RECONNECTED"
    assert publications[-1]["missing_before"] == ["tcp/28001"]
    assert publications[-1]["recovery_class_port"] == 28001
    assert publications[-1]["router_restarted"] is False


def test_monitor_retries_endpoints_when_missing_class_has_no_transport(monkeypatch):
    reconnects = []
    retries = []
    publications = []
    observations = iter([status(2), status(2)])
    clock = [0.0]
    def monotonic():
        clock[0] += 10.0
        return clock[0]
    monkeypatch.setattr("multipath.launcher.time.monotonic", monotonic)
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints",
                        lambda *_args: {("udp", 28003)})
    def reconnect(path, port):
        reconnects.append((path, port))
        raise RuntimeError("Router has no matching WAN class transport to reconnect yet")
    monkeypatch.setattr("multipath.launcher._reconnect_class", reconnect)
    monkeypatch.setattr("multipath.launcher._retry_wan_endpoints",
                        lambda path: retries.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 2
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "files": {"router.json5": "/router.json5"},
                "router_environment": {"RMW_MULTIPATH_ROUTER_CONTROL_SOCKET":
                                       "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == [("/router.control", 28003)]
    assert retries == ["/router.control"]
    assert publications[-1]["state"] == "WAN_ENDPOINTS_RETRIED"
    assert publications[-1]["scheduled_links"] == 4


def test_missing_class_lane_rebuilds_transport_without_duplicates(monkeypatch):
    reconnects = []
    retries = []
    publications = []
    observations = iter([status(2), status(2)])
    clock = [0.0]
    def monotonic():
        clock[0] += 10.0
        return clock[0]
    monkeypatch.setattr("multipath.launcher.time.monotonic", monotonic)
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._missing_wan_endpoints",
                        lambda *_args: {("udp", 28003)})
    def reconnect(path, port):
        reconnects.append((path, port))
        raise RuntimeError("Router has no matching WAN class transport to reconnect yet")
    monkeypatch.setattr("multipath.launcher._reconnect_class", reconnect)
    monkeypatch.setattr("multipath.launcher._inventory_wan_endpoints",
                        lambda _path: frozenset({("tcp", 28000)}))
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: reconnects.append(("wan", path)) or 3)
    monkeypatch.setattr("multipath.launcher._retry_wan_endpoints",
                        lambda path: retries.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 2
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "files": {"router.json5": "/router.json5"},
                "router_environment": {"RMW_MULTIPATH_ROUTER_CONTROL_SOCKET":
                                       "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert reconnects == [("/router.control", 28003), ("wan", "/router.control")]
    assert retries == []
    assert publications[-1]["state"] == "WAN_PEER_TRANSPORT_REBUILT"
    assert publications[-1]["scheduled_links"] == 3


def test_generation_change_rebuilds_peer_when_missing_lane_has_no_transport(monkeypatch):
    # After the per-trial VPN restart the peer came back with only its 28000
    # lane.  Closing "the transport owning 28001" finds nothing (count 0); the
    # monitor must rebuild the peer transport instead of retrying the same
    # class reconnect forever.
    observations = iter([generation_status("process-1"), generation_status("process-1"),
                         generation_status("process-2"), generation_status("process-2"),
                         generation_status("process-2"), generation_status("process-2")])
    lanes = {("tcp", port) for port in range(28000, 28004)}
    rebuilds = []
    publications = []
    monkeypatch.setattr("multipath.launcher._request",
                        lambda *_args, **_kwargs: next(observations))
    monkeypatch.setattr("multipath.launcher._published_path_count", lambda: None)
    monkeypatch.setattr("multipath.launcher._expected_wan_endpoints", lambda _manifest: lanes)
    monkeypatch.setattr("multipath.launcher._inventory_wan_endpoints",
                        lambda _path: frozenset({("tcp", 28000), ("tcp", 40000)}))
    def no_owner(_path, _port):
        raise RuntimeError("Router has no matching WAN class transport to reconnect yet")
    monkeypatch.setattr("multipath.launcher._reconnect_class", no_owner)
    monkeypatch.setattr("multipath.launcher._reconnect_wan",
                        lambda path: rebuilds.append(path) or 4)
    monkeypatch.setattr("multipath.launcher._update_recovery_publication",
                        lambda _directory, value: publications.append(value))
    class Router:
        pid = 42
        @staticmethod
        def poll(): return None
    class Stop:
        calls = 0
        def wait(self, _seconds):
            self.calls += 1
            return self.calls > 6
    data = {"omr": {"control_socket": "/omr.sock"}, "node": {"id": "a"}}
    manifest = {"fingerprint": "f", "router_environment": {
        "RMW_MULTIPATH_ROUTER_CONTROL_SOCKET": "/router.control"}}
    _recovery_monitor(data, manifest, Router(), Stop())
    assert rebuilds == ["/router.control"]
    assert publications[-1]["state"] == "VPN_PROCESS_PEER_TRANSPORT_REBUILT"
