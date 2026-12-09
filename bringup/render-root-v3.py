#!/usr/bin/env python3
"""Render root enrollment for OMR-owned MPTCP and shared MPQUIC.

The user supplies one JSON5 policy. An administrator separately enrolls the
already installed OMR resources in a protected delegation file; applications
cannot choose executables, credentials, namespaces, route tables or gateways.
"""
import argparse
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "control"))
from multipath.config import load, peer_classes


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value):
        raise ValueError("invalid root enrollment identifier")
    return value


def delegation(path, node_id, peer_id):
    value = json.loads(Path(path).read_text())
    if set(value) != {"schema_version", "nodes"} or value["schema_version"] != 1:
        raise ValueError("unsupported OMR delegation schema")
    node = value["nodes"].get(node_id)
    if not isinstance(node, dict) or set(node) != {"role", "peers"}:
        raise ValueError(f"OMR delegation has no node {node_id}")
    peer = node["peers"].get(peer_id)
    if not isinstance(peer, dict) or set(peer) != {"omr_shared"}:
        raise ValueError(f"OMR delegation has no peer {peer_id}")
    return node["role"], peer["omr_shared"]


def validate_shared(value, required_ports, transports, role):
    required = {"l2_profile", "peer_status", "destination", "local_address", "ports",
                "uplink_interface", "gateway", "route_table", "rule_priority"}
    optional = {"mptcp", "protocol_control", "port_management", "transport_peer_id"}
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
        raise ValueError("invalid OMR shared delegation")
    if not set(required_ports) <= set(value["ports"]):
        raise ValueError("OMR delegation does not contain every derived communication port")
    if "mptcp" in transports and value.get("mptcp") is not True:
        raise ValueError("MPTCP is selected but not enabled in the OMR delegation")
    if "mpquic" in transports and role == "router" and "protocol_control" not in value:
        raise ValueError("MPQUIC requires the OMR protocol-control delegation")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--uid", type=int, default=1000)
    parser.add_argument("--gid", type=int, default=1000)
    parser.add_argument("--omr-delegation", default="/etc/rmw-multipath/omr-delegation.json")
    args = parser.parse_args()
    data = load(args.config)
    node_id = identifier(data["node"]["id"])
    management = data["omr"]["management_interfaces"]
    if management == "auto":
        raise ValueError("root enrollment requires explicit management interfaces")
    # "auto" enrolls the data NICs present now; the OMR services themselves
    # follow NICs that are plugged in later (see multipath.provision).
    from multipath.provision import data_interfaces
    interfaces = data_interfaces(data["omr"], wired_only=data["node"]["role"] == "router")[1]
    args.output.mkdir(parents=True, exist_ok=True)
    enrolled_peers = {}
    generated = []
    for peer in data["peers"]:
        peer_id = identifier(peer["id"])
        role, shared = delegation(args.omr_delegation, node_id, peer_id)
        if role != data["node"]["role"]:
            raise ValueError("OMR delegated role differs from JSON5 role")
        transports = sorted(peer["transports"])
        class_names = peer_classes(data, peer_id)
        ports = [data["communication"]["classes"][name]["port"] for name in class_names]
        validate_shared(shared, ports, transports, role)
        shared = dict(shared, role=role)
        profile = {
            "allowed_uids": sorted({0, args.uid}), "allowed_gid": args.gid,
            "allowed_interfaces": interfaces, "management_interfaces": management,
            "state_directory": f"/var/lib/rmw-multipath-backend-{node_id}-{peer_id}",
            "modes": {name: {} for name in transports}, "omr_shared": shared,
        }
        backend = args.output / f"backend-{peer_id}.json"
        backend.write_text(json.dumps(profile, indent=2) + "\n")
        backend.chmod(0o600)
        instance = f"{node_id}-{peer_id}"
        enrolled_peers[peer_id] = {
            "backend_socket": f"/run/rmw-multipath-backend-{instance}/backend.sock",
            "transports": transports,
        }
        generated.append({"peer": peer_id, "instance": instance, "backend": str(backend),
                          "transports": transports})
    enrollment = {
        "schema_version": 1, "allowed_uids": [args.uid], "allowed_gid": args.gid,
        "nodes": {node_id: {"role": data["node"]["role"],
            "interfaces": list(dict.fromkeys(interfaces + management)), "peers": enrolled_peers}},
    }
    agent = args.output / "omr-agent.json"
    agent.write_text(json.dumps(enrollment, indent=2) + "\n")
    agent.chmod(0o600)
    print(json.dumps({"omr_agent": str(agent), "backends": generated,
                      "ownership": "OpenMPTCProuter", "host_managed_mqvpn": False}, indent=2))


if __name__ == "__main__":
    main()
