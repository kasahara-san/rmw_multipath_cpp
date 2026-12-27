"""Small user-facing launcher for the generated Router runtime."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from .config import ConfigError, find_config, load
from .router import generate


def runtime_directory():
    base = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return Path(base) / "rmw_multipath" / "current"


def _write(path, value, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.chmod(mode)
    temporary.replace(path)


def _boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def _lock(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    handle = (directory / "router.lock").open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise RuntimeError("one rmw_multipath Router is already running for this user") from error
    os.set_inheritable(handle.fileno(), True)
    return handle


def _request(socket_path, operation, value, timeout=15):
    payload = json.dumps({"operation": operation, "value": value}, separators=(",", ":")).encode()
    if len(payload) > 1024 * 1024:
        raise RuntimeError("OMR request is too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(socket_path)
        client.sendall(struct.pack("!I", len(payload)) + payload)
        header = client.recv(4)
        if len(header) != 4:
            raise RuntimeError("OMR service returned an incomplete response")
        length = struct.unpack("!I", header)[0]
        if length > 1024 * 1024:
            raise RuntimeError("OMR response is too large")
        chunks = bytearray()
        while len(chunks) < length:
            part = client.recv(length - len(chunks))
            if not part:
                raise RuntimeError("OMR service closed its response")
            chunks.extend(part)
    response = json.loads(chunks)
    if not response.get("ok"):
        raise RuntimeError("OMR rejected the configuration: " + str(response.get("error", "unknown error")))
    return response.get("value")


def prepare(config_file, *, apply_network=True, router_pid=None):
    data = load(config_file)
    directory = runtime_directory()
    manifest = generate(data, directory)
    omr_intent = json.loads(Path(manifest["files"]["omr.json"]).read_text())
    omr_status = {"state": "NOT_APPLIED", "reason": "render-only"}
    if apply_network:
        # OMR may need to create native VPN state after boot.  The privileged
        # backend has a bounded 180 s transaction and rollback; match that
        # boundary instead of abandoning a still-running apply after 15 s.
        omr_status = _request(data["omr"]["control_socket"], "apply", omr_intent, timeout=180)
        if omr_status.get("state") not in {"CONNECTED", "DEGRADED", "WAITING_FOR_PEER"}:
            raise RuntimeError("OMR did not reach a usable state: " + str(omr_status.get("state")))
    publication = {
        "schema_version": 2,
        "config": str(Path(config_file).expanduser().resolve()),
        "config_fingerprint": manifest["fingerprint"],
        "boot_id": _boot_id(),
        "router_pid": router_pid,
        "router_id": manifest["router_id"],
        "local_socket": manifest["local_socket"],
        "session_config": manifest["files"]["session.json5"],
        "native_policy": manifest["files"]["native.json"],
        "router_config": manifest["files"]["router.json5"],
        "omr_status": omr_status,
        "local_ready": True,
        "created_at": time.time(),
        "valid_until": time.time() + 31 * 24 * 3600,
    }
    _write(directory.parent / "default.json", publication)
    return data, manifest, publication


def _core_executable(argv0):
    configured = os.environ.get("RMW_MULTIPATH_ROUTER_CORE")
    if configured:
        return Path(configured)
    adjacent = Path(argv0).resolve().parent / "rmw_zenohd_core"
    if adjacent.is_file():
        return adjacent
    # Source-tree development build.
    candidates = [
        Path(__file__).parents[2] / "install" / "rmw_multipath_cpp" / "lib" / "rmw_multipath_cpp" / "rmw_zenohd_core",
        Path("/opt/ros/humble/lib/rmw_multipath_cpp/rmw_zenohd_core"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("rmw_zenohd_core is not installed")


def _path_count(status):
    """Count current authenticated physical paths in a root OMR status.

    Missing, stale, or malformed observations are UNKNOWN rather than zero;
    only an explicit current peer state with an empty candidate list is an
    outage sample.
    """
    peers = status.get("peers") if isinstance(status, dict) else None
    if not isinstance(peers, dict) or not peers:
        return None
    total = 0
    observed = False
    now = time.time()
    for row in peers.values():
        if not isinstance(row, dict) or not row.get("ok"):
            continue
        active = row.get("active")
        if not isinstance(active, dict):
            continue
        candidates = active.get("authenticated_candidates")
        if not isinstance(candidates, list):
            continue
        observed = True
        total += sum(1 for candidate in candidates if isinstance(candidate, dict)
                     and candidate.get("expires_at", now + 1) > now)
    return total if observed else None


def _published_path_count(path=Path("/run/multipath-peer-network/status.json"), *, now=None):
    """Read the fresh, root-published physical path count when available.

    The OMR apply/status response intentionally contains a cached transaction
    snapshot.  It is useful for tunnel state, but it can miss a short complete
    underlay outage.  The peer-network daemon publishes the live authenticated
    selection every reconciliation cycle, including an explicit empty list.
    """
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("selected_paths"), list):
        return None
    now = time.time() if now is None else now
    acquired = value.get("acquired_at", value.get("observed_at"))
    ttl = value.get("ttl_seconds")
    expires = value.get("expires_at")
    if type(expires) in {int, float} and expires < now:
        return None
    if (type(acquired) in {int, float} and type(ttl) in {int, float} and
            acquired + ttl < now):
        return None
    return len(value["selected_paths"])


def _tunnel_generation(status):
    """Return stable per-peer TUN/process identity from current OMR status."""
    peers = status.get("peers") if isinstance(status, dict) else None
    if not isinstance(peers, dict) or not peers:
        return None
    rows = []
    for peer, row in sorted(peers.items()):
        active = row.get("active") if isinstance(row, dict) and row.get("ok") else None
        routing = active.get("routing") if isinstance(active, dict) else None
        generation = routing.get("tunnel_generation") if isinstance(routing, dict) else None
        if not isinstance(generation, dict):
            continue
        rows.append((peer, generation.get("ifindex"), tuple(generation.get("ipv4") or ()),
                     tuple(generation.get("connections") or ())))
    return tuple(rows) if rows else None


def _tunnel_generation_absent(generation):
    """True when a reported native process currently has no usable TUN."""
    return bool(generation) and all(
        (not ifindex) or not addresses
        for _peer, ifindex, addresses, _connections in generation
    )


def _native_client_generation(status):
    """Return the server-side native MPQUIC client generation indicator."""
    peers = status.get("peers") if isinstance(status, dict) else None
    if not isinstance(peers, dict) or not peers:
        return None
    rows = []
    for peer, row in sorted(peers.items()):
        active = row.get("active") if isinstance(row, dict) and row.get("ok") else None
        native = active.get("native_mpquic") if isinstance(active, dict) else None
        # A client reports no stable client count.  The shared server reports
        # an exact fresh count, which changes when a replaced native client
        # leaves an old inner transport alongside its replacement.
        clients = native.get("clients") if isinstance(native, dict) and native.get("status") == "FRESH" else None
        if type(clients) is int:
            rows.append((peer, clients))
    return tuple(rows) if rows else None


def _reconnect_wan(control_socket):
    """Close the Router's WAN peer transport and return scheduled link count."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(control_socket)
        client.sendall(b"\x00")  # priority zero closes the complete WAN transport
        response = bytearray()
        while len(response) < 4:
            part = client.recv(4 - len(response))
            if not part:
                raise RuntimeError("Router link-control response was incomplete")
            response.extend(part)
    count = struct.unpack("!I", response)[0]
    if count >= 2 ** 31:
        raise RuntimeError("Router rejected WAN link recovery")
    # Zero means that the Router did not yet own a WAN peer transport.  This
    # is common while the native VPN/TUN is returning after all underlays were
    # absent.  Treat it as retryable instead of consuming the outage or
    # generation transition and waiting for Zenoh's eventual natural retry.
    if count == 0:
        raise RuntimeError("Router has no WAN peer transport to reconnect yet")
    return count


def _reconnect_class(control_socket, port):
    """Close the peer transport owning one class port for atomic recovery."""
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("invalid WAN class port")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(control_socket)
        client.sendall(b"\xfe" + struct.pack("!H", port))
        response = bytearray()
        while len(response) < 4:
            part = client.recv(4 - len(response))
            if not part:
                raise RuntimeError("Router class-recovery response was incomplete")
            response.extend(part)
    count = struct.unpack("!i", response)[0]
    if count < 0:
        raise RuntimeError("Router rejected WAN class recovery")
    if count == 0:
        raise RuntimeError("Router has no matching WAN class transport to reconnect yet")
    return count


def _retry_wan_endpoints(control_socket):
    """Restart configured WAN connector tasks when no transport exists."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(control_socket)
        client.sendall(b"\xfd")
        response = bytearray()
        while len(response) < 4:
            part = client.recv(4 - len(response))
            if not part:
                raise RuntimeError("Router endpoint-retry response was incomplete")
            response.extend(part)
    count = struct.unpack("!i", response)[0]
    if count < 0:
        raise RuntimeError("Router rejected configured WAN endpoint retry")
    if count == 0:
        raise RuntimeError("Router has no configured WAN endpoints to retry")
    return count


def _router_link_inventory(control_socket):
    """Return the Router's authoritative native-link inventory."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(control_socket)
        client.sendall(b"\xff")
        header = bytearray()
        while len(header) < 4:
            part = client.recv(4 - len(header))
            if not part:
                raise RuntimeError("Router inventory response was incomplete")
            header.extend(part)
        length = struct.unpack("!I", header)[0]
        if length > 1024 * 1024:
            raise RuntimeError("Router inventory response is too large")
        payload = bytearray()
        while len(payload) < length:
            part = client.recv(length - len(payload))
            if not part:
                raise RuntimeError("Router inventory payload was incomplete")
            payload.extend(part)
    value = json.loads(payload)
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise RuntimeError("Router returned a malformed link inventory")
    return value


def _inventory_wan_endpoints(control_socket):
    endpoints = set()
    for link in _router_link_inventory(control_socket):
        for locator in (link.get("source"), link.get("destination")):
            if not isinstance(locator, str):
                continue
            match = re.match(r"^(tcp|udp)/.*:(\d+)(?:[?#]|$)", locator)
            if match:
                endpoints.add((match.group(1), int(match.group(2))))
    return frozenset(endpoints)


def _wan_peer_generation(control_socket):
    """Identify the current native WAN peer from the Router's own links.

    A reconnecting connector commonly replaces one client with another so the
    VPN server's sampled client *count* remains one.  TCP/UDP locators still
    change because the replacement owns new ephemeral ports.  Keep the full
    locator pairs here so the listener can observe that otherwise invisible
    one-for-one replacement.
    """
    rows = []
    for link in _router_link_inventory(control_socket):
        source = str(link.get("source", ""))
        destination = str(link.get("destination", ""))
        if (re.match(r"^(tcp|udp)/", source) or
                re.match(r"^(tcp|udp)/", destination)):
            rows.append((source, destination))
    return tuple(sorted(rows))


def _expected_wan_endpoints(manifest):
    """Return protocol/port pairs that this Router must actively connect."""
    try:
        config = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    except (KeyError, OSError, ValueError):
        return frozenset()
    expected = set()
    for endpoint in config.get("connect", {}).get("endpoints", []):
        match = re.match(r"^(tcp|udp)/.*:(\d+)(?:[?#]|$)", endpoint)
        if match:
            expected.add((match.group(1), int(match.group(2))))
    return frozenset(expected)


def _process_wan_endpoints(pid):
    """Read connected INET sockets owned by one Router process."""
    inodes = set()
    try:
        for descriptor in (Path("/proc") / str(pid) / "fd").iterdir():
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            match = re.fullmatch(r"socket:\[(\d+)\]", target)
            if match:
                inodes.add(match.group(1))
    except OSError:
        return frozenset()
    endpoints = set()
    for protocol, table in (("tcp", "tcp"), ("tcp", "tcp6"),
                            ("udp", "udp"), ("udp", "udp6")):
        try:
            lines = (Path("/proc") / str(pid) / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[9] not in inodes or fields[3] != "01":
                continue
            try:
                remote_port = int(fields[2].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if remote_port:
                endpoints.add((protocol, remote_port))
    return frozenset(endpoints)


def _missing_wan_endpoints(router, manifest, control_socket=None):
    observed = (_inventory_wan_endpoints(control_socket) if control_socket else
                _process_wan_endpoints(router.pid))
    return _expected_wan_endpoints(manifest) - observed


def _repair_missing_lane(control_socket, missing):
    """Re-open the lowest missing class lane; return (links, outcome).

    The Router can only close a transport that owns the port.  When the peer
    came back with some lanes but none owning the missing port (for example
    only 28000 after a VPN restart), retrying the class close can never
    succeed: rebuild the peer transport so every lane is re-opened exactly
    once, or restart the connectors when no lane exists at all.
    """
    port = sorted(missing, key=lambda item: (item[1], item[0]))[0][1]
    try:
        return _reconnect_class(control_socket, port), "CLASS_RECONNECTED"
    except RuntimeError as error:
        if "no matching WAN class transport" not in str(error):
            raise
    try:
        other_lanes = _inventory_wan_endpoints(control_socket)
    except (OSError, RuntimeError, ValueError):
        other_lanes = frozenset()
    if other_lanes:
        return _reconnect_wan(control_socket), "PEER_TRANSPORT_REBUILT"
    return _retry_wan_endpoints(control_socket), "ENDPOINTS_RETRIED"


def _update_recovery_publication(directory, value):
    path = directory.parent / "default.json"
    try:
        publication = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    publication["recovery_monitor"] = value
    _write(path, publication)


def _recovery_monitor(data, manifest, router, stop_event, network_applied=True):
    """Reconnect only WAN links after a confirmed all-path outage/recovery."""
    control_socket = manifest["router_environment"]["RMW_MULTIPATH_ROUTER_CONTROL_SOCKET"]
    connector_role = bool(_expected_wan_endpoints(manifest))
    directory = runtime_directory()
    had_paths = False
    outage_samples = 0
    recovery_samples = 0
    outage_confirmed = False
    tunnel_generation = None
    pending_generation = None
    generation_samples = 0
    native_generation = None
    pending_native_generation = None
    native_generation_samples = 0
    peer_generation = None
    pending_peer_generation = None
    peer_generation_samples = 0
    peer_generation_settle_until = 0.0
    missing_link_samples = 0
    link_grace_until = time.monotonic() + 8
    last_link_reconnect = 0.0
    awaiting_server_client_replacement = False
    last = None
    while not stop_event.wait(2):
        if router.poll() is not None:
            return
        if not network_applied:
            try:
                intent = json.loads(Path(manifest["files"]["omr.json"]).read_text())
                applied = _request(data["omr"]["control_socket"], "apply", intent, timeout=180)
                if applied.get("state") not in {"CONNECTED", "DEGRADED", "WAITING_FOR_PEER"}:
                    raise RuntimeError("OMR did not reach a usable state: " +
                                       str(applied.get("state")))
                network_applied = True
                _update_recovery_publication(directory, {
                    "state": "NETWORK_APPLIED", "observed_at": time.time(),
                    "omr_state": applied.get("state"), "router_restarted": False})
                publication_path = directory.parent / "default.json"
                publication = json.loads(publication_path.read_text())
                publication["omr_status"] = applied
                _write(publication_path, publication)
            except (OSError, RuntimeError, ValueError) as error:
                _update_recovery_publication(directory, {
                    "state": "WAITING_FOR_OMR", "error": str(error),
                    "observed_at": time.time(), "local_ready": True})
                continue
        # The peer-network publication is local and remains available while
        # every WAN path is absent.  Read it before the OMR status RPC: that
        # RPC can time out during the exact outage we need to observe.
        published_count = _published_path_count()
        snapshot_count = None
        generation = None
        native = None
        try:
            status = _request(data["omr"]["control_socket"], "status", {
                "node_id": data["node"]["id"],
                "config_fingerprint": manifest["fingerprint"],
            }, timeout=2)
            snapshot_count = _path_count(status)
            generation = _tunnel_generation(status)
            native = _native_client_generation(status)
        except (OSError, RuntimeError, ValueError):
            pass
        # Prefer the current peer-network publication.  Fall back to the OMR
        # transaction snapshot on deployments without that daemon.
        count = published_count if published_count is not None else snapshot_count
        if count is None:
            continue
        if not connector_role and count > 0:
            try:
                current_peer_generation = _wan_peer_generation(control_socket)
            except (OSError, RuntimeError, ValueError):
                current_peer_generation = None
            if current_peer_generation:
                now_monotonic = time.monotonic()
                if peer_generation is None or now_monotonic < peer_generation_settle_until:
                    # Establish a baseline after startup or after our own
                    # one-shot rebuild.  The rebuild itself necessarily gives
                    # the replacement another set of ephemeral locators.
                    peer_generation = current_peer_generation
                    pending_peer_generation = None
                    peer_generation_samples = 0
                elif (current_peer_generation != peer_generation and not outage_confirmed and
                      set(current_peer_generation) & set(peer_generation)):
                    # Some previous locator pairs survive: the connector only
                    # re-dialled one class lane (its own missing-link repair).
                    # That is not a client replacement; rebuilding every lane
                    # here would tear down the lanes it just kept and make the
                    # two monitors trigger each other.
                    peer_generation = current_peer_generation
                    pending_peer_generation = None
                    peer_generation_samples = 0
                elif current_peer_generation != peer_generation and not outage_confirmed:
                    if pending_peer_generation == current_peer_generation:
                        peer_generation_samples += 1
                    else:
                        pending_peer_generation = current_peer_generation
                        peer_generation_samples = 1
                    if peer_generation_samples >= 2:
                        try:
                            links = _reconnect_wan(control_socket)
                        except (OSError, RuntimeError) as error:
                            _update_recovery_publication(directory, {
                                "state": "VPN_SERVER_PEER_REPLACEMENT_RETRY",
                                "error": str(error), "path_count": count,
                                "observed_at": time.time()})
                            continue
                        _update_recovery_publication(directory, {
                            "state": "VPN_SERVER_PEER_REPLACED",
                            "scheduled_links": links, "path_count": count,
                            "observed_at": time.time(),
                            "ROS_nodes_restarted": False,
                            "router_restarted": False})
                        # Capture the next stable locators without treating the
                        # effect of this rebuild as a second replacement.
                        peer_generation = None
                        pending_peer_generation = None
                        peer_generation_samples = 0
                        peer_generation_settle_until = now_monotonic + 10
                        awaiting_server_client_replacement = False
                        if native is not None:
                            native_generation = native
                        link_grace_until = now_monotonic + 10
                        continue
                else:
                    pending_peer_generation = None
                    peer_generation_samples = 0
        if native is not None:
            if native_generation is None:
                native_generation = native
            elif native != native_generation and count > 0 and not outage_confirmed:
                if pending_native_generation == native:
                    native_generation_samples += 1
                else:
                    pending_native_generation = native
                    native_generation_samples = 1
                if native_generation_samples >= 2:
                    if not connector_role:
                        if outage_confirmed or awaiting_server_client_replacement:
                            try:
                                links = _reconnect_wan(control_socket)
                            except (OSError, RuntimeError) as error:
                                _update_recovery_publication(directory, {
                                    "state": "VPN_SERVER_RECOVERY_RETRY", "error": str(error),
                                    "path_count": count, "observed_at": time.time()})
                                continue
                            state = "VPN_SERVER_LINKS_RECONNECTED"
                            awaiting_server_client_replacement = False
                        else:
                            links = 0
                            state = "VPN_SERVER_CLIENT_GENERATION_OBSERVED"
                        _update_recovery_publication(directory, {
                            "state": state, "scheduled_links": links, "path_count": count,
                            "before_native_clients": native_generation,
                            "after_native_clients": native, "observed_at": time.time(),
                            "ROS_nodes_restarted": False, "router_restarted": False})
                        native_generation = native
                        pending_native_generation = None
                        native_generation_samples = 0
                        link_grace_until = time.monotonic() + 10
                        continue
                    try:
                        try:
                            missing = _missing_wan_endpoints(router, manifest, control_socket)
                        except (OSError, RuntimeError, ValueError):
                            missing = None
                        if missing == set():
                            links = 0
                            state = "VPN_SERVER_LINKS_PRESERVED"
                        elif missing:
                            links, outcome = _repair_missing_lane(control_socket, missing)
                            state = "VPN_SERVER_" + outcome
                        else:
                            links = _reconnect_wan(control_socket)
                            state = "VPN_SERVER_LINKS_RECONNECTED"
                        _update_recovery_publication(directory, {
                            "state": state,
                            "scheduled_links": links, "path_count": count,
                            "missing_before": ([f"{protocol}/{port}"
                                                for protocol, port in sorted(missing)]
                                               if isinstance(missing, (set, frozenset)) else None),
                            "before_native_clients": native_generation,
                            "after_native_clients": native,
                            "observed_at": time.time(),
                            "ROS_nodes_restarted": False, "router_restarted": False})
                        native_generation = native
                        pending_native_generation = None
                        native_generation_samples = 0
                        link_grace_until = time.monotonic() + 10
                    except (OSError, RuntimeError) as error:
                        _update_recovery_publication(directory, {
                            "state": "VPN_SERVER_RECOVERY_RETRY", "error": str(error),
                            "path_count": count, "observed_at": time.time()})
                continue
            else:
                pending_native_generation = None
                native_generation_samples = 0
        generation_reconnected = False
        if generation is not None:
            if tunnel_generation is None:
                tunnel_generation = generation
            elif generation != tunnel_generation and count > 0 and not outage_confirmed:
                if pending_generation == generation:
                    generation_samples += 1
                else:
                    pending_generation = generation
                    generation_samples = 1
                if generation_samples >= 2:
                    # Record disappearance as a generation boundary.  Trying
                    # to rotate Zenoh links while the native TUN is absent
                    # cannot succeed and, more importantly, would leave the
                    # old generation installed so its later return no longer
                    # looks like a recovery transition.
                    if _tunnel_generation_absent(generation):
                        last = {"state": "VPN_TUNNEL_ABSENT", "scheduled_links": 0,
                                "path_count": count,
                                "before_generation": tunnel_generation,
                                "after_generation": generation,
                                "observed_at": time.time(),
                                "ROS_nodes_restarted": False,
                                "router_restarted": False}
                        tunnel_generation = generation
                        pending_generation = None
                        generation_samples = 0
                        _update_recovery_publication(directory, last)
                        continue
                    try:
                        recovered_absent_tunnel = (
                            connector_role and
                            _tunnel_generation_absent(tunnel_generation) and
                            not _tunnel_generation_absent(generation)
                        )
                        try:
                            missing = _missing_wan_endpoints(router, manifest, control_socket)
                        except (OSError, RuntimeError, ValueError):
                            missing = None
                        if recovered_absent_tunnel and missing:
                            links = _retry_wan_endpoints(control_socket)
                            state = "VPN_WAN_ENDPOINTS_RETRIED"
                        elif recovered_absent_tunnel or missing == set():
                            links = 0
                            state = ("VPN_TUNNEL_LINKS_PRESERVED" if recovered_absent_tunnel else
                                     "VPN_PROCESS_LINKS_PRESERVED")
                        elif missing:
                            links, outcome = _repair_missing_lane(control_socket, missing)
                            state = "VPN_PROCESS_" + outcome
                        else:
                            links = _reconnect_wan(control_socket)
                            state = "VPN_PROCESS_LINKS_RECONNECTED"
                        last = {"state": state,
                                "scheduled_links": links, "path_count": count,
                                "missing_before": ([f"{protocol}/{port}"
                                                    for protocol, port in sorted(missing)]
                                                   if isinstance(missing, (set, frozenset)) else None),
                                "before_generation": tunnel_generation,
                                "after_generation": generation,
                                "observed_at": time.time(),
                                "ROS_nodes_restarted": False, "router_restarted": False}
                        tunnel_generation = generation
                        pending_generation = None
                        generation_samples = 0
                        generation_reconnected = True
                        link_grace_until = time.monotonic() + 10
                        _update_recovery_publication(directory, last)
                    except (OSError, RuntimeError) as error:
                        _update_recovery_publication(directory, {
                            "state": "VPN_PROCESS_RECOVERY_RETRY", "error": str(error),
                            "path_count": count, "observed_at": time.time()})
                continue
            else:
                pending_generation = None
                generation_samples = 0
        if generation_reconnected:
            link_grace_until = time.monotonic() + 10
            continue
        if count > 0:
            had_paths = True
            outage_samples = 0
            if not outage_confirmed and time.monotonic() >= link_grace_until:
                try:
                    missing = _missing_wan_endpoints(router, manifest, control_socket)
                except (OSError, RuntimeError, ValueError):
                    missing = set()
                if missing:
                    missing_link_samples += 1
                    if missing_link_samples >= 2 and time.monotonic() - last_link_reconnect >= 15:
                        try:
                            # A connected UDP socket can remain visible in
                            # /proc after Zenoh has dropped the native link.
                            # Recover using the Router's own inventory and the
                            # missing class port so the owning peer transport
                            # and its declaration state are rebuilt together.
                            missing_port = sorted(missing, key=lambda item: (item[1], item[0]))[0][1]
                            links, outcome = _repair_missing_lane(control_socket, missing)
                            state = {"CLASS_RECONNECTED": "WAN_CLASS_LINKS_RECONNECTED"}.get(
                                outcome, "WAN_" + outcome)
                            last_link_reconnect = time.monotonic()
                            link_grace_until = last_link_reconnect + 10
                            missing_link_samples = 0
                            _update_recovery_publication(directory, {
                                "state": state,
                                "scheduled_links": links,
                                "recovery_class_port": missing_port,
                                "missing_before": [f"{protocol}/{port}"
                                                   for protocol, port in sorted(missing)],
                                "path_count": count, "observed_at": time.time(),
                                "ROS_nodes_restarted": False, "router_restarted": False})
                        except (OSError, RuntimeError) as error:
                            _update_recovery_publication(directory, {
                                "state": "WAN_CLASS_LINK_RECOVERY_RETRY", "error": str(error),
                                "missing": [f"{protocol}/{port}"
                                            for protocol, port in sorted(missing)],
                                "path_count": count, "observed_at": time.time()})
                    continue
                missing_link_samples = 0
            if not outage_confirmed:
                continue
            recovery_samples += 1
            if recovery_samples < 2:
                continue
            if not connector_role:
                awaiting_server_client_replacement = True
                _update_recovery_publication(directory, {
                    "state": "WAN_LISTENER_WAITING_FOR_CLIENT_REPLACEMENT", "scheduled_links": 0,
                    "path_count": count, "observed_at": time.time(),
                    "ROS_nodes_restarted": False, "router_restarted": False})
                link_grace_until = time.monotonic() + 10
                outage_confirmed = False
                recovery_samples = 0
                if native is not None:
                    # Keep the pre-outage client count so a replacement is
                    # still detected if it arrives after physical paths do.
                    pass
                continue
            last = {"state": "WAN_CONNECTOR_PATHS_RESTORED", "scheduled_links": 0,
                    "path_count": count, "observed_at": time.time(),
                    "ROS_nodes_restarted": False, "router_restarted": False}
            _update_recovery_publication(directory, last)
            link_grace_until = time.monotonic() + 10
            outage_confirmed = False
            recovery_samples = 0
            if generation is not None:
                tunnel_generation = generation
            if native is not None:
                native_generation = native
            continue
        recovery_samples = 0
        if not had_paths:
            continue
        outage_samples += 1
        if outage_samples >= 2 and not outage_confirmed:
            outage_confirmed = True
            last = {"state": "WAITING_FOR_PATHS", "path_count": 0,
                    "observed_at": time.time(), "ROS_local_transport_preserved": True}
            _update_recovery_publication(directory, last)


def run_router(config_file, argv0):
    directory = runtime_directory()
    lock = _lock(directory)
    # Start the local Router independently of OMR boot order.  Its WAN
    # endpoints already have retry semantics; the monitor applies the root
    # network intent when the privileged service becomes available.
    data, manifest, _ = prepare(config_file, apply_network=False, router_pid=os.getpid())
    environment = dict(os.environ)
    environment.update(manifest["router_environment"])
    environment["RMW_MULTIPATH_CONFIG_FILE"] = str(Path(config_file).expanduser().resolve())
    environment["RMW_MULTIPATH_ROUTER_LOCK_FD"] = str(lock.fileno())
    core = _core_executable(argv0)
    router = subprocess.Popen([str(core)], env=environment)
    publication = json.loads((directory.parent / "default.json").read_text())
    publication["router_pid"] = router.pid
    _write(directory.parent / "default.json", publication)
    stopping = False
    monitor_stop = threading.Event()
    monitor = threading.Thread(target=_recovery_monitor,
        args=(data, manifest, router, monitor_stop, False), daemon=True)
    monitor.start()
    def stop(_signum, _frame):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        router.terminate()
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    code = router.wait()
    monitor_stop.set()
    monitor.join(timeout=7)
    return code


def status(config_file):
    try:
        data = load(config_file)
    except ConfigError as error:
        # A broken save: still show what the watch made of it.
        return {"config_error": str(error), "config_apply": _config_apply(config_file),
                "observed_at": time.time()}
    try:
        omr = _request(data["omr"]["control_socket"], "status", {
            "node_id": data["node"]["id"], "config_fingerprint": None,
        }, timeout=5)
    except (OSError, RuntimeError, ValueError) as error:
        omr = {"state": "UNKNOWN", "error": str(error), "observed_at": time.time(), "expires_at": time.time()}
    publication_path = runtime_directory().parent / "default.json"
    publication = None
    try:
        publication = json.loads(publication_path.read_text())
        pid = publication.get("router_pid")
        if not pid:
            raise RuntimeError("router pid is unavailable")
        os.kill(pid, 0)
    except (OSError, ValueError, RuntimeError) as error:
        publication = {"state": "STOPPED", "error": str(error)}
    return {"node_id": data["node"]["id"], "router": publication, "omr": omr,
            "config_apply": _config_apply(config_file), "observed_at": time.time()}


def _config_apply(config_file, status_file=None):
    """How the last save of node.json5 was applied (rmw-multipath-apply.service)."""
    from . import provision
    from .config import find_config
    status = provision.read_apply_status(status_file)
    if status is None:
        return {"state": "NOT_INSTALLED",
                "hint": "run `sudo ./multipath omr` (control PC) once; afterwards saving "
                        "node.json5 applies it on its own"}
    path = find_config(config_file)
    if path is not None and str(path) == status.get("config") and status.get("state") != "applying":
        if provision.file_sha256_or_none(path) != status.get("config_sha256"):
            status = dict(status, state="pending",
                          message="node.json5 changed after this; it is applied a few seconds after saving")
    return status


def run_plain_router(argv0):
    """No configuration: behave exactly like the upstream rmw_zenoh Router."""
    print("rmw-multipath: no configuration found; starting a local rmw_zenoh-compatible "
          "Router (this PC only). Run `multipath init` and `multipath pair` to connect PCs.",
          file=sys.stderr)
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("RMW_MULTIPATH_")}
    core = str(_core_executable(argv0))
    os.execve(core, [core], environment)


def _domain(arguments, onboarding):
    """`multipath domain`: show or change ROS_DOMAIN_ID in the node file."""
    if arguments.number is not None:
        number = onboarding._domain(arguments.number)
        backup = onboarding.set_domain(number, arguments.config)
        print(f"ROS_DOMAIN_ID is now {number} on this PC (previous node.json5: {backup})" if backup
              else f"= ROS_DOMAIN_ID is already {number} on this PC")
    if arguments.robots:
        onboarding.align_domains(arguments.robots == "same", arguments.config)
    path = find_config(arguments.config)
    if path is None:
        raise ConfigError("no configuration found; run `multipath setup` first")
    data = load(path)
    node = data["node"]
    if arguments.number is None:
        print(f"ROS_DOMAIN_ID on this PC: {node['ros_domain_id']}")
    if node["role"] == "server" and data["peers"]:
        aligned = node.get("align_robot_domains", False)
        print("robot PCs: " + (f"set to {node['ros_domain_id']} by `sudo ./multipath omr`" if aligned
                               else "each keeps its own value"))
        if aligned and (arguments.number is not None or arguments.robots):
            print("Run `sudo ./multipath omr` now to change the robot PCs.")
    return 0


def _onboarding(arguments):
    from . import onboarding
    if arguments.command == "init":
        management = None
        if arguments.no_management:
            management = []
        elif arguments.management:
            management = arguments.management
        result = onboarding.init(arguments.output, node_id=arguments.id, role=arguments.role,
                                 management=management, system=arguments.system,
                                 force=arguments.force)
        print(json.dumps(result, indent=2))
        return 0
    if arguments.command == "configure":
        management = [] if arguments.no_management else arguments.management
        result = onboarding.configure(role=arguments.role, node_id=arguments.id, domain=arguments.domain,
                                      management=management, force=arguments.force,
                                      interactive=sys.stdin.isatty())
        print(f"wrote {result['config']} (this PC is {result['node_id']})")
        return 0
    if arguments.command == "domain":
        return _domain(arguments, onboarding)
    if arguments.pair_command == "code":
        print(onboarding.pairing_code(arguments.config))
        return 0
    if arguments.pair_command == "ask":
        # Exit status 3: no robot at all, so there is nothing to set up.  Robots
        # registered earlier count: after `multipath down` they need no new line.
        added = onboarding.ask_robots(arguments.config)
        onboarding.ask_domains(arguments.config)
        return 0 if added or load(find_config(arguments.config))["peers"] else 3
    if arguments.pair_command == "join":
        result = onboarding.join_control(arguments.code, arguments.expected, arguments.config,
                                         arguments.replace, sys.stdin.isatty(), arguments.domain)
        print(f"registered control PC {result['peer']} (previous node.json5: {result['backup']})"
              if result["changed"] else f"= already registered with control PC {result['peer']}")
        return 0
    print(json.dumps(onboarding.add_peer(arguments.code, arguments.config), indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="rmw-multipath")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "render", "run", "status"):
        command = commands.add_parser(name)
        command.add_argument("--config", help="default: RMW_MULTIPATH_CONFIG_FILE, "
                             "<repository>/config/node.json5, ~/.config/rmw_multipath/node.json5, "
                             "/etc/rmw-multipath/node.json5")
        if name == "render":
            command.add_argument("--output")
    init = commands.add_parser("init", help="write a node configuration from this PC")
    init.add_argument("--output", help="default: <repository>/config/node.json5")
    init.add_argument("--system", action="store_true", help="write /etc/rmw-multipath/node.json5")
    init.add_argument("--id", help="node id (default: host name)")
    init.add_argument("--role", choices=("server", "router"),
                      help="default: decided by `multipath pair`")
    init.add_argument("--management", action="append",
                      help="interface reserved for SSH/Internet (default: default-route interface)")
    init.add_argument("--no-management", action="store_true",
                      help="also use the default-route interface for ROS data")
    init.add_argument("--force", action="store_true")
    configure = commands.add_parser("configure", help="write the node file, asking what only you "
                                    "can decide (used by `multipath setup`)")
    configure.add_argument("--role", choices=("server", "router"),
                           help="server: control PC, router: robot PC")
    configure.add_argument("--id", help="node id (default: host name and four digits of this PC)")
    configure.add_argument("--domain", type=int, help="ROS_DOMAIN_ID (default: the current one)")
    configure.add_argument("--management", action="append",
                           help="interface reserved for SSH/Internet (default: default-route interface)")
    configure.add_argument("--no-management", action="store_true",
                           help="also use the default-route interface for ROS data")
    configure.add_argument("--force", action="store_true")
    pair = commands.add_parser("pair", help="exchange pairing codes between two PCs")
    pair_commands = pair.add_subparsers(dest="pair_command", required=True)
    code = pair_commands.add_parser("code", help="print this PC's pairing code")
    code.add_argument("--config")
    add = pair_commands.add_parser("add", help="add the other PC from its pairing code")
    add.add_argument("code")
    add.add_argument("--config")
    ask = pair_commands.add_parser("ask", help="control PC: paste robot codes one after another")
    ask.add_argument("--config")
    join = pair_commands.add_parser("join", help="robot: register the control PC "
                                    "(run over SSH by `multipath omr`)")
    join.add_argument("code")
    join.add_argument("--as", dest="expected", help="the name the control PC knows this robot by")
    join.add_argument("--replace", action="store_true", help="leave another control PC without asking")
    join.add_argument("--domain", type=int, help="also set this robot's ROS_DOMAIN_ID")
    join.add_argument("--config")
    domain = commands.add_parser("domain", help="show or change this PC's ROS_DOMAIN_ID")
    domain.add_argument("number", nargs="?", help="0 to 232")
    domain.add_argument("--robots", choices=("same", "own"),
                        help="control PC: give every robot this PC's value, or let each keep its own")
    domain.add_argument("--config")
    arguments = parser.parse_args(argv)
    if arguments.command in {"init", "configure", "pair", "domain"}:
        try:
            return _onboarding(arguments)
        except (EOFError, KeyboardInterrupt):
            print("\nrmw-multipath: stopped; nothing more was written", file=sys.stderr)
            return 130
        except (ConfigError, OSError, ValueError) as error:
            print(f"rmw-multipath: {error}", file=sys.stderr)
            return 2
    try:
        arguments.config = find_config(arguments.config)
    except ConfigError as error:
        print(f"rmw-multipath: {error}", file=sys.stderr)
        return 2
    if arguments.config is None:
        if arguments.command == "run":
            try:
                return run_plain_router(sys.argv[0])
            except (OSError, RuntimeError) as error:
                print(f"rmw-multipath: {error}", file=sys.stderr)
                return 2
        print("rmw-multipath: no configuration found; run `multipath init` or pass --config",
              file=sys.stderr)
        return 2
    try:
        if arguments.command == "validate":
            data = load(arguments.config)
            print(json.dumps({"ok": True, "node_id": data["node"]["id"]}))
            return 0
        if arguments.command == "render":
            data = load(arguments.config)
            output = Path(arguments.output) if arguments.output else runtime_directory()
            print(json.dumps(generate(data, output), indent=2))
            return 0
        if arguments.command == "status":
            print(json.dumps(status(arguments.config), indent=2))
            return 0
        return run_router(arguments.config, sys.argv[0])
    except (ConfigError, OSError, RuntimeError, ValueError) as error:
        print(f"rmw-multipath: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

