"""Privileged boundary between one JSON5 intent and enrolled OMR backends.

The service never accepts commands, unit names, credentials, file paths or
interface names from an unprivileged caller.  A root-owned enrollment maps a
node and its peers to already installed OpenMPTCProuter backend sockets.  This
keeps NIC discovery, MPTCP, MQVPN/XQUIC and route recovery inside OMR while the
RMW process remains an ordinary user process.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import re
import socket
import struct
import time


MAX_MESSAGE = 1024 * 1024
STATE_NAMES = {"CONNECTED", "DEGRADED", "WAITING_FOR_PEER", "ERROR", "RELEASED"}
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


def _safe_root_file(path):
    path = Path(path).resolve()
    stat = path.stat()
    if stat.st_uid != 0 or stat.st_mode & 0o022 or not path.is_file():
        raise PermissionError(f"{path} must be a root-owned, non-writable regular file")
    return path


def load_enrollment(path):
    value = json.loads(_safe_root_file(path).read_text())
    if set(value) != {"schema_version", "allowed_uids", "allowed_gid", "nodes"}:
        raise ValueError("invalid OMR enrollment fields")
    if value["schema_version"] != 1:
        raise ValueError("unsupported OMR enrollment schema")
    if (not isinstance(value["allowed_uids"], list) or not value["allowed_uids"] or
            any(type(uid) is not int or uid < 1 for uid in value["allowed_uids"])):
        raise ValueError("invalid allowed_uids")
    if type(value["allowed_gid"]) is not int or value["allowed_gid"] < 1:
        raise ValueError("invalid allowed_gid")
    if not isinstance(value["nodes"], dict) or not value["nodes"]:
        raise ValueError("nodes must not be empty")
    for node_id, node in value["nodes"].items():
        if not IDENTIFIER.fullmatch(node_id) or set(node) != {"role", "peers", "interfaces"}:
            raise ValueError("invalid enrolled node")
        if node["role"] not in {"server", "router"} or not isinstance(node["peers"], dict):
            raise ValueError("invalid enrolled role or peers")
        if not isinstance(node["interfaces"], list) or any(
                not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", item)
                for item in node["interfaces"]):
            raise ValueError("invalid enrolled interfaces")
        for peer_id, peer in node["peers"].items():
            if not IDENTIFIER.fullmatch(peer_id) or set(peer) != {"backend_socket", "transports"}:
                raise ValueError("invalid enrolled peer")
            backend = Path(peer["backend_socket"])
            if not backend.is_absolute() or ".." in backend.parts:
                raise ValueError("backend_socket must be absolute")
            if (not isinstance(peer["transports"], list) or not peer["transports"] or
                    set(peer["transports"]) - {"mptcp", "mpquic"}):
                raise ValueError("invalid enrolled transports")
    return value


def validate_intent(intent, enrollment):
    if not isinstance(intent, dict) or set(intent) != {
            "schema_version", "role", "node_id", "config_fingerprint", "interfaces",
            "management_interfaces", "discovery", "peers", "transports", "classes"}:
        raise ValueError("invalid OMR intent fields")
    if intent["schema_version"] != 1 or intent["role"] not in {"server", "router"}:
        raise ValueError("invalid OMR intent schema or role")
    node = enrollment["nodes"].get(intent["node_id"])
    if not node or node["role"] != intent["role"]:
        raise PermissionError("node and role are not root-enrolled")
    interfaces = intent["interfaces"]
    if interfaces != "auto" and (not isinstance(interfaces, list) or
            set(interfaces) - set(node["interfaces"])):
        raise PermissionError("requested interface is not root-enrolled")
    if not isinstance(intent["management_interfaces"], list) or set(
            intent["management_interfaces"]) - set(node["interfaces"]):
        raise PermissionError("management interface is not root-enrolled")
    if intent["discovery"] not in {"multicast", "static"}:
        raise ValueError("unsupported discovery mode")
    if not re.fullmatch(r"[0-9a-f]{64}", intent["config_fingerprint"]):
        raise ValueError("invalid configuration fingerprint")
    classes = intent["classes"]
    if not isinstance(classes, list) or not 1 <= len(classes) <= 128:
        raise ValueError("invalid communication classes")
    by_name = {}
    for row in classes:
        required = {"id", "priority", "reliability", "transport", "express", "queue_size",
                    "allow_reliable_compatibility", "port", "dscp"}
        optional = {"maximum_frequency_hz", "bandwidth_limit_mbps", "timeout_ms"}
        if not isinstance(row, dict) or not required <= set(row) or set(row) - required - optional:
            raise ValueError("invalid class fields")
        if (not IDENTIFIER.fullmatch(row["id"]) or row["id"] in by_name or
                row["transport"] not in {"mptcp", "mpquic"} or
                row["reliability"] not in {"reliable", "best_effort", "inherit"} or
                type(row["port"]) is not int or not 1024 <= row["port"] <= 65535 or
                type(row["dscp"]) is not int or not 0 <= row["dscp"] <= 63 or
                type(row["priority"]) is not int or not 1 <= row["priority"] <= 7):
            raise ValueError("invalid class value")
        by_name[row["id"]] = row
    peers = intent["peers"]
    if not isinstance(peers, list) or not peers:
        raise ValueError("peers must not be empty")
    seen = set()
    for peer in peers:
        if not isinstance(peer, dict) or set(peer) != {
                "id", "zenoh_id", "addresses", "interfaces", "certificate_common_name",
                "transports", "classes"}:
            raise ValueError("invalid peer intent")
        peer_id = peer["id"]
        enrolled = node["peers"].get(peer_id)
        if not enrolled or peer_id in seen:
            raise PermissionError("peer is not uniquely root-enrolled")
        seen.add(peer_id)
        if set(peer["transports"]) - set(enrolled["transports"]):
            raise PermissionError("peer transport is not root-enrolled")
        if not isinstance(peer["classes"], list) or set(peer["classes"]) - set(by_name):
            raise ValueError("peer references an unknown class")
        for transport, runtime in peer["transports"].items():
            if set(runtime) != {"subnet", "local_address", "peer_address", "interface", "udp_port"}:
                raise ValueError("invalid derived transport runtime")
            # The generated interface is an observation key; it is never used
            # as an arbitrary host command argument by this service.
            if transport not in enrolled["transports"]:
                raise PermissionError("derived transport is not enrolled")
    return node, by_name


def _backend(socket_path, request, timeout=180):
    payload = json.dumps(request, separators=(",", ":")).encode() + b"\n"
    if len(payload) > 65536:
        raise ValueError("delegated backend request is too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(socket_path)
        client.sendall(payload)
        client.shutdown(socket.SHUT_WR)
        raw = bytearray()
        while True:
            part = client.recv(65536)
            if not part:
                break
            raw.extend(part)
            if len(raw) > MAX_MESSAGE:
                raise RuntimeError("delegated backend response is too large")
    response = json.loads(raw)
    if not response.get("ok"):
        raise RuntimeError(str(response.get("error", "OMR backend rejected request")))
    return response


def backend_request(intent, peer, classes):
    selected = {name: classes[name] for name in peer["classes"]}
    if not selected:
        raise ValueError(f"peer {peer['id']} has no communication classes")
    default_mode = min(selected.values(), key=lambda row: (row["priority"], row["id"]))["transport"]
    class_rows = {}
    for name, row in selected.items():
        class_rows[name] = {key: row[key] for key in (
            "priority", "reliability", "port", "dscp", "transport")}
        class_rows[name]["mode"] = class_rows[name].pop("transport")
        if "bandwidth_limit_mbps" in row:
            class_rows[name]["bandwidth_limit_mbps"] = row["bandwidth_limit_mbps"]
    # Every enabled transport, also one that no class uses yet: otherwise its
    # settings stay at the OMR image's own default (a fresh image selects
    # MPTCP bbr), which the control PC may not offer, and OMR rejects the
    # whole configuration.
    protocols = {name: {"scheduler": settings["scheduler"],
                        "congestion_control": settings["congestion_control"]}
                 for name, settings in intent["transports"].items() if settings["enabled"]}
    return {"operation": "apply", "mode": default_mode, "site": intent["node_id"],
            "classes": class_rows,
            # Classes are selected by their generated Zenoh multipath class
            # (the delegated port), so two transports may deliberately share
            # the same ROS/Zenoh priority and reliability without collapsing
            # into one WAN flow.
            "network": {"priority_control": True, "link_class_selection": True,
                        "qos_interfaces": [], "protocols": protocols}}


def _state_from_backend(values):
    states = []
    observations = []
    for value in values.values():
        active = value.get("active", value)
        states.append(str(active.get("state", active.get("active", {}).get("state", "UNKNOWN"))))
        for flow in active.get("flows", []):
            if flow.get("process_running") is False or flow.get("tun_exists") is False:
                observations.append(False)
            established = flow.get("vpn", {}).get("established")
            if established is not None:
                observations.append(bool(established))
    if any(state in {"ERROR", "UNKNOWN"} for state in states):
        return "DEGRADED" if any(state not in {"ERROR", "UNKNOWN"} for state in states) else "ERROR"
    if any("WAITING" in state or state == "RELEASED" for state in states):
        return "WAITING_FOR_PEER"
    if False in observations:
        return "WAITING_FOR_PEER"
    if observations and all(observations):
        return "CONNECTED"
    # A process and TUN alone do not prove that a VPN peer or ROS data plane is
    # connected.  Client MQVPN 0.19.2 has no status endpoint, so retain an
    # explicit degraded/unknown observation until an external delivery probe
    # supplies stronger evidence.
    return "DEGRADED"


class OMRAgent:
    def __init__(self, enrollment, state_directory):
        self.enrollment = enrollment
        self.state = Path(state_directory)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _write(self, name, value):
        path = self.state / name
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, indent=2) + "\n")
        temporary.chmod(0o600)
        temporary.replace(path)

    def apply(self, intent):
        node, classes = validate_intent(intent, self.enrollment)
        previous = None
        intent_path = self.state / "active-intent.json"
        if intent_path.exists():
            previous = json.loads(intent_path.read_text())
            if previous.get("config_fingerprint") == intent["config_fingerprint"]:
                # A fingerprint is supplied by the unprivileged generator.  It
                # is an idempotency key, not an authority token.  Never let a
                # caller reuse a committed key for different policy content:
                # doing so would bypass both the backend transaction and its
                # root-owned port/mode validation on the fast path.
                if previous != intent:
                    raise PermissionError(
                        "configuration fingerprint was reused for a different OMR intent")
                current = self.status(intent["node_id"])
                # Backend processes deliberately keep no untrusted policy
                # across a restart.  A persisted agent fingerprint therefore
                # cannot by itself prove that the live OMR application routes
                # and class proxies are still applied.  Reapply an identical
                # intent when any enrolled backend reports RELEASED; otherwise
                # preserve the no-restart fast path.
                def active_state(value):
                    active = value.get("active", value) if isinstance(value, dict) else {}
                    return active.get("state")
                if not any(active_state(value) == "RELEASED"
                           for value in current.get("peers", {}).values()):
                    return current
        responses = {}
        applied = []
        try:
            for peer in intent["peers"]:
                socket_path = node["peers"][peer["id"]]["backend_socket"]
                responses[peer["id"]] = _backend(socket_path, backend_request(intent, peer, classes))
                applied.append(peer["id"])
        except Exception:
            # Reapply the prior committed intent when possible.  With no prior
            # state, release only peers changed by this transaction.
            if previous:
                try:
                    previous_node, previous_classes = validate_intent(previous, self.enrollment)
                    for peer in previous["peers"]:
                        _backend(previous_node["peers"][peer["id"]]["backend_socket"],
                                 backend_request(previous, peer, previous_classes))
                except Exception:
                    pass
            else:
                for peer_id in applied:
                    try:
                        _backend(node["peers"][peer_id]["backend_socket"], {"operation": "release"})
                    except Exception:
                        pass
            raise
        self._write("active-intent.json", intent)
        status = {"state": _state_from_backend(responses), "peers": responses,
                  "config_fingerprint": intent["config_fingerprint"],
                  "observed_at": time.time(), "expires_at": time.time() + 5}
        self._write("status.json", status)
        return status

    def status(self, node_id):
        node = self.enrollment["nodes"].get(node_id)
        if not node:
            raise PermissionError("node is not root-enrolled")
        values = {}
        for peer_id, peer in node["peers"].items():
            try:
                values[peer_id] = _backend(peer["backend_socket"], {"operation": "status"}, timeout=10)
            except Exception as error:
                values[peer_id] = {"state": "ERROR", "error": str(error)}
        now = time.time()
        result = {"state": _state_from_backend(values), "peers": values,
                  "observed_at": now, "expires_at": now + 5}
        self._write("status.json", result)
        return result

    def release(self, node_id):
        node = self.enrollment["nodes"].get(node_id)
        if not node:
            raise PermissionError("node is not root-enrolled")
        values = {}
        for peer_id, peer in node["peers"].items():
            values[peer_id] = _backend(peer["backend_socket"], {"operation": "release"})
        (self.state / "active-intent.json").unlink(missing_ok=True)
        return {"state": "RELEASED", "peers": values, "observed_at": time.time(),
                "expires_at": time.time() + 5}

    def request(self, request):
        if not isinstance(request, dict) or set(request) != {"operation", "value"}:
            raise ValueError("invalid OMR request envelope")
        operation, value = request["operation"], request["value"]
        if operation == "apply":
            return self.apply(value)
        if operation == "status" and isinstance(value, dict) and set(value) <= {
                "node_id", "config_fingerprint"} and "node_id" in value:
            return self.status(value["node_id"])
        if operation == "release" and isinstance(value, dict) and set(value) == {"node_id"}:
            return self.release(value["node_id"])
        raise ValueError("unsupported OMR operation")

    def serve(self, address):
        address = Path(address)
        address.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        address.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(address))
            os.chown(address, 0, self.enrollment["allowed_gid"])
            os.chmod(address, 0o660)
            listener.listen(16)
            while True:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(15)
                    _, uid, _ = struct.unpack("3i", connection.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    try:
                        if uid not in self.enrollment["allowed_uids"]:
                            raise PermissionError("caller uid is not root-enrolled")
                        header = connection.recv(4)
                        if len(header) != 4:
                            raise ValueError("incomplete request header")
                        length = struct.unpack("!I", header)[0]
                        if not 0 < length <= MAX_MESSAGE:
                            raise ValueError("invalid request size")
                        raw = bytearray()
                        while len(raw) < length:
                            part = connection.recv(length - len(raw))
                            if not part:
                                raise ValueError("incomplete request")
                            raw.extend(part)
                        result = {"ok": True, "value": self.request(json.loads(raw))}
                    except Exception as error:
                        result = {"ok": False, "error": str(error)}
                    encoded = json.dumps(result, separators=(",", ":")).encode()
                    connection.sendall(struct.pack("!I", len(encoded)) + encoded)


def main(argv=None):
    parser = argparse.ArgumentParser(description="root-enrolled OpenMPTCProuter control boundary")
    parser.add_argument("--enrollment", default="/etc/rmw-multipath/omr-agent.json")
    parser.add_argument("--socket", default="/run/rmw-multipath/omr.sock")
    parser.add_argument("--state", default="/var/lib/rmw-multipath")
    arguments = parser.parse_args(argv)
    OMRAgent(load_enrollment(arguments.enrollment), arguments.state).serve(arguments.socket)


if __name__ == "__main__":
    main()
