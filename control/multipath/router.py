"""Generate one Zenoh Router, peer-mode RMW sessions and OMR intent.

ROS sessions use the official rmw_zenoh peer topology: every session connects
to the one local Router and advertises a loopback listener.  Gossip therefore
creates direct local peer links, while remote PCs are reachable only through
the Router's OMR overlay links.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shlex

from .config import (PRIORITY_DSCP, SERVER_APPLICATION_ADDRESS, allows_unlisted, derived_zenoh_id, expand_rules, fingerprint,
                     peer_classes, peer_runtime)


PRIORITY_NAMES = {
    1: "real_time", 2: "interactive_high", 3: "interactive_low", 4: "data_high",
    5: "data", 6: "data_low", 7: "background",
}
MESSAGES = [
    "put", "delete", "query", "reply", "declare_subscriber", "declare_queryable",
    "liveliness_token", "liveliness_query", "declare_liveliness_subscriber",
]


def _merge(base, patch):
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _default(name):
    return json.loads((Path(__file__).parent / "defaults" / f"{name}.json").read_text())


def router_id(node):
    return node.get("router_id") or derived_zenoh_id(node["id"])


def _data_key(domain, name):
    return f"{domain}/{name.lstrip('/')}/*/*"


def _graph_key(domain, name, kind):
    return f"@ros2_lv/{domain}/*/*/*/{kind}/*/*/*/{name.replace('/', '%')}/*/*/*"


def _rule_peer(data, rule):
    local = data["node"]["id"]
    return rule["to"] if rule["from"] == local else rule["from"]


def _classes_for_peer(data, peer_id):
    return peer_classes(data, peer_id)


# Send buffer of a class TCP lane.  The lane's next hop is always the local
# OMR proxy (sslocal for MPTCP, MQVPN's Hybrid TCP lane for MPQUIC), a sub-ms
# hop, so its own bandwidth-delay product is tiny; the kernel's autotuning
# nevertheless grew the buffer to ~2.4 MB.  Zenoh's drop congestion control
# only discards a sample once a write blocks, so every byte queued below it
# becomes latency instead: 172 KB camera frames arrived ~4 s late on MPTCP at
# the same delivered rate (A2, 2026-12-12).  Linux doubles the value.
LANE_SEND_BUFFER = 65536

# Zenoh's default transport lease (transport.link.tx.lease).
LEASE_MS = 60000


def _endpoint(protocol, address, port, priority, reliable, dscp, *, control=False):
    host = f"[{address}]" if ":" in address and not address.startswith("[") else address
    priority_range = f"0-{priority}" if control else str(priority)
    buffer = f";so_sndbuf={LANE_SEND_BUFFER}" if protocol == "tcp" else ""
    return (f"{protocol}/{host}:{port}?prio={priority_range};rel={int(reliable)}"
            f"#dscp=0x{dscp << 2:02x}{buffer}")


def _wan_endpoints(data):
    node = data["node"]
    classes = data["communication"]["classes"]
    listen, connect = [], []
    peer_interfaces = {}
    used = []
    for peer in data["peers"]:
        selected = _classes_for_peer(data, peer["id"])
        if not selected:
            continue
        # The deterministic mpq*/omt* names identify OMR-internal resources.
        # They do not exist in the host namespace when OMR owns the data plane,
        # so they must never be used as a Zenoh host-interface ACL.  An
        # operator may explicitly bind a peer to the enrolled application-side
        # bridge; otherwise the authenticated Zenoh id and protocol remain the
        # deny-by-default subject boundary.
        peer_interfaces[peer["id"]] = ([] if peer["interfaces"] == "auto"
                                        else list(peer["interfaces"]))
        control_class = min(selected, key=lambda name: (classes[name]["priority"], classes[name]["port"]))
        for transport in peer["transports"]:
            runtime = peer_runtime(data, peer["id"], transport)
            # Keep the internal interface in the manifest/runtime intent only.
        for class_name in sorted(selected, key=lambda name: classes[name]["port"]):
            settings = classes[class_name]
            transport = settings["transport"]
            if transport not in peer["transports"]:
                raise ValueError(f"peer {peer['id']} does not enable class transport {transport}")
            runtime = peer_runtime(data, peer["id"], transport)
            lanes = []
            # Every class has a reliable graph lane.  Best-effort ROS payloads
            # still use UDP below, while Interest/Declare/queryable state uses
            # the TCP lane on the same reserved port.  Without this pair the
            # remote graph can show a name but cannot establish the matching
            # subscriber/queryable route for the UDP payload.
            lanes.append(("tcp", True))
            if transport == "mpquic" and settings["reliability"] in {"best_effort", "inherit"}:
                lanes.append(("udp", False))
            for protocol, reliable in lanes:
                endpoint_address = (data["omr"].get("application_address", SERVER_APPLICATION_ADDRESS)
                    if node["role"] == "server" else
                    peer.get("application_address", SERVER_APPLICATION_ADDRESS))
                endpoint = _endpoint(protocol, endpoint_address,
                    settings["port"], settings["priority"], reliable, settings["dscp"],
                    control=class_name == control_class and reliable)
                target = listen if node["role"] == "server" else connect
                # A control PC serving several robots listens once per class:
                # every robot connects to the same application address/port.
                if endpoint not in target:
                    target.append(endpoint)
                used.append({"peer": peer["id"], "class": class_name, "transport": transport,
                             "protocol": protocol, "endpoint": endpoint})
    return listen, connect, peer_interfaces, used


def _acl(data, peer_interfaces):
    domain = data["node"]["logical_domain"]
    local_id = data["node"]["id"]
    rules = []
    assignments = {"local": []}

    def add(subject, label, keys, messages, flows):
        item = {"id": f"{subject}-{label}-{len(rules)}", "key_exprs": keys,
                "messages": messages, "flows": flows, "permission": "allow"}
        rules.append(item)
        assignments.setdefault(subject, []).append(item["id"])

    # Graph queries and node lifetime are necessary for the explicitly allowed
    # entities; entity tokens remain filtered below.
    for peer in peer_interfaces:
        add(peer, "graph-query", [f"@ros2_lv/{domain}/**"],
            ["liveliness_query", "declare_liveliness_subscriber"], ["ingress", "egress"])
        add(peer, "node-lifetime", [f"@ros2_lv/{domain}/*/*/*/NN/**"],
            ["liveliness_token", "put", "delete", "reply"], ["ingress", "egress"])
        add("local", f"{peer}-graph-query", [f"@ros2_lv/{domain}/**"],
            ["liveliness_query", "declare_liveliness_subscriber"], ["ingress", "egress"])
        add("local", f"{peer}-node-lifetime", [f"@ros2_lv/{domain}/*/*/*/NN/**"],
            ["liveliness_token", "put", "delete", "reply"], ["ingress", "egress"])

    if allows_unlisted(data):
        # rmw_zenoh-equivalent exchange with each enrolled peer.  The peer
        # subject is still bound to its Zenoh id and protocols below.
        for peer in peer_interfaces:
            # `**` never matches a verbatim chunk such as `@adv`, so the
            # Transient Local history (AdvancedPublisher cache) is listed too.
            keys = [f"{domain}/**", f"{domain}/**/@adv/**", f"@ros2_lv/{domain}/**"]
            add(peer, "all", keys, MESSAGES, ["ingress", "egress"])
            add("local", f"{peer}-all", keys, MESSAGES, ["ingress", "egress"])

    for rule in expand_rules(data):
        peer = _rule_peer(data, rule)
        if peer not in peer_interfaces:
            continue
        outgoing = rule["from"] == local_id
        wan_forward = "egress" if outgoing else "ingress"
        wan_reverse = "ingress" if outgoing else "egress"
        local_forward = "ingress" if outgoing else "egress"
        local_reverse = "egress" if outgoing else "ingress"
        key = _data_key(domain, rule["name"])
        if rule["kind"] == "topic":
            definitions = [
                ("data", [key], ["put", "delete", "reply"], wan_forward, local_forward),
                ("interest", [key], ["declare_subscriber"], wan_reverse, local_reverse),
                ("history", [key + "/@adv/**"], MESSAGES, "both", "both"),
                ("publisher", [_graph_key(domain, rule["name"], "MP")],
                 ["liveliness_token", "put", "delete", "reply"], wan_forward, local_forward),
                ("subscriber", [_graph_key(domain, rule["name"], "MS")],
                 ["liveliness_token", "put", "delete", "reply"], wan_reverse, local_reverse),
            ]
        else:
            definitions = [
                ("query", [key], ["query"], wan_forward, local_forward),
                ("reply", [key], ["reply", "declare_queryable"], wan_reverse, local_reverse),
                ("client", [_graph_key(domain, rule["name"], "SC")],
                 ["liveliness_token", "put", "delete", "reply"], wan_forward, local_forward),
                ("server", [_graph_key(domain, rule["name"], "SS")],
                 ["liveliness_token", "put", "delete", "reply"], wan_reverse, local_reverse),
            ]
        for label, keys, messages, wan_flow, local_flow in definitions:
            add(peer, label, keys, messages,
                ["ingress", "egress"] if wan_flow == "both" else [wan_flow])
            add("local", f"{peer}-{label}", keys, messages,
                ["ingress", "egress"] if local_flow == "both" else [local_flow])

    subjects = [{"id": "local", "link_protocols": ["unixsock-stream"]}]
    peers = {peer["id"]: peer for peer in data["peers"]}
    for peer_id, interfaces in peer_interfaces.items():
        subject = {"id": peer_id, "link_protocols": ["tcp", "udp"],
                   "zids": [peers[peer_id]["zenoh_id"]]}
        if interfaces:
            subject["interfaces"] = sorted(set(interfaces))
        subjects.append(subject)
    policies = [{"id": subject, "rules": ids, "subjects": [subject]}
                for subject, ids in assignments.items() if ids]
    return {"enabled": True, "default_permission": "deny", "rules": rules,
            "subjects": subjects, "policies": policies}


def _qos(data):
    classes = data["communication"]["classes"]
    domain = data["node"]["logical_domain"]
    rows, downsampling = [], []
    if allows_unlisted(data):
        settings = classes[data["communication"]["defaults"]["class"]]
        key = f"{domain}/**"
        rows.append({
            "id": "class-0", "key_exprs": [key, key + "/@adv/**"],
            "link_protocols": ["tcp", "udp"], "messages": ["put", "delete", "query"],
            "flows": ["ingress", "egress"],
            "overwrite": {
                "priority": PRIORITY_NAMES[settings["priority"]],
                "express": settings["express"],
                "congestion_control": settings["congestion_control"],
                "multipath_class": settings["port"],
            },
        })
        if "maximum_frequency_hz" in settings:
            downsampling.append({
                "id": "rate-0", "flows": ["egress"], "link_protocols": ["tcp", "udp"],
                "messages": ["put"],
                "rules": [{"key_expr": key, "freq": settings["maximum_frequency_hz"]}],
            })
        return rows, downsampling
    seen = set()
    for rule in expand_rules(data):
        settings = classes[rule["class"]]
        key = _data_key(domain, rule["name"])
        # Before the check below: the outgoing half of a bidirectional topic
        # can come second, and one limit per topic serves every peer.
        limited = ("rate", rule["name"], rule["class"])
        if (rule["kind"] == "topic" and rule["from"] == data["node"]["id"] and
                "maximum_frequency_hz" in settings and limited not in seen):
            seen.add(limited)
            downsampling.append({
                "id": f"rate-{len(downsampling)}", "flows": ["egress"],
                "link_protocols": ["tcp", "udp"], "messages": ["put"],
                "rules": [{"key_expr": key, "freq": settings["maximum_frequency_hz"]}],
            })
        identity = (rule["kind"], rule["name"], rule["class"])
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({
            "id": f"class-{len(rows)}", "key_exprs": [key, key + "/@adv/**"],
            # Zenoh network QoS overwrite deliberately excludes replies: the
            # upstream schema states that reply QoS cannot be overwritten.
            # Reply permission remains present in the ACL below and the reply
            # inherits the queryable/application priority.
            "link_protocols": ["tcp", "udp"], "messages": ["put", "delete", "query"],
            "flows": ["ingress", "egress"],
            "overwrite": {
                "priority": PRIORITY_NAMES[settings["priority"]],
                "express": settings["express"],
                "congestion_control": settings["congestion_control"],
                "multipath_class": settings["port"],
            },
        })
    return rows, downsampling


def _native_policy(data):
    local = data["node"]["id"]
    classes = data["communication"]["classes"]
    native = {
        "schema_version": 1,
        "history_query_timeout_ms": min(data["zenoh"]["queries_default_timeout_ms"], 60000),
        "domain_map": [{"local": data["node"]["ros_domain_id"], "logical": data["node"]["logical_domain"]}],
        "publishers": [], "queries": [],
    }
    if allows_unlisted(data):
        settings = classes[data["communication"]["defaults"]["class"]]
        # Services and Actions keep the RMW's express RPC defaults.
        native["publishers"].append({"name_regex": "^/.*$", "priority": settings["priority"],
                                     "express": settings["express"]})
        return native
    for rule in expand_rules(data):
        settings = classes[rule["class"]]
        row = {"name_regex": "^" + re.escape(rule["name"]) + "$",
               "priority": settings["priority"], "express": settings["express"]}
        if rule["kind"] == "topic" and rule["from"] == local:
            native["publishers"].append(row)
        elif rule["kind"] == "service" and rule["from"] == local:
            row["timeout_ms"] = rule.get("timeout_ms", settings.get("timeout_ms", 300000
                if rule["name"].endswith("/_action/get_result") else 10000))
            native["queries"].append(row)
    return native


def generate(data, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    socket_path = data["zenoh"]["local_socket"]
    if socket_path == "auto":
        socket_path = str(directory / "router.sock")
    if len(socket_path.encode()) > 100:
        raise ValueError("generated Zenoh Unix socket path is too long")

    listen, connect, peer_interfaces, links = _wan_endpoints(data)
    local_endpoint = "unixsock-stream/" + socket_path
    qos, downsampling = _qos(data)
    queue_sizes = {name: 2 for name in ("control", "real_time", "interactive_high",
        "interactive_low", "data_high", "data", "data_low", "background")}
    for settings in data["communication"]["classes"].values():
        queue_sizes[PRIORITY_NAMES[settings["priority"]]] = settings["queue_size"]
    router_patch = {
        "mode": "router", "id": router_id(data["node"]),
        "listen": {"endpoints": [local_endpoint, *listen], "exit_on_failure": False, "timeout_ms": -1},
        "connect": {"endpoints": connect, "exit_on_failure": False, "timeout_ms": -1},
        "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": True, "multihop": False}},
        "access_control": _acl(data, peer_interfaces),
        "qos": {"network": qos}, "downsampling": downsampling,
        "queries_default_timeout": data["zenoh"]["queries_default_timeout_ms"],
        "transport": {
            "unicast": {"max_links": max(16, len(links) + len(connect) + 1), "qos": {"enabled": True}},
            "shared_memory": {"enabled": data["zenoh"]["shared_memory"]},
            # Immediate batching limits latency inside each independent class
            # sequence space. Queue limits, fragmentation and congestion
            # control remain active.
            # keep_alive is the number of KeepAlives per lease (60 s).  The
            # upstream value 2 sends one every 30 s, so losing a single one
            # on a UDP class lane expires the lease, after which the whole
            # WAN transport is rebuilt and the declarations go out of step.
            # One every 10 s tolerates five consecutive losses.
            # Drop congestion control: a message that cannot be queued within
            # wait_before_drop is discarded whole, at admission.  A fragmented
            # message that has started (an image is ~170 batches of 1 KB) is
            # finished: cutting it partway discards every fragment already on
            # the wire.  With the class lanes' bounded buffers a 172 KB image
            # takes 3-4 s at 0.5 Mbit/s per path, and the former 1 s limit cut
            # nearly all of them (2.3 MB sent, 0.7 MB delivered, B2 2026-12-12).
            # The remaining bound is the lease: a link stuck that long is dead.
            "link": {"tx": {"batch_size": 1024, "keep_alive": 6, "queue": {
                "size": queue_sizes, "batching": {"enabled": False},
                "congestion_control": {"drop": {
                    "max_wait_before_drop_fragments": LEASE_MS * 1000}}}}},
        },
    }
    session_patch = {
        "mode": "peer",
        "connect": {"endpoints": [local_endpoint], "exit_on_failure": True, "timeout_ms": -1},
        "listen": {"endpoints": ["tcp/127.0.0.1:0"], "exit_on_failure": True},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": True, "multihop": False,
                       "target": {"peer": ["router", "peer"]},
                       "autoconnect": {"peer": ["peer"]},
                       "autoconnect_strategy": {"peer": {"to_peer": "greater-zid", "to_router": "always"}}},
        },
        "transport": {"shared_memory": {"enabled": data["zenoh"]["shared_memory"]}},
    }
    router_config = _merge(_default("router"), router_patch)
    session_config = _merge(_default("session"), session_patch)
    native = _native_policy(data)

    peer_rows = []
    for peer in data["peers"]:
        peer_rows.append({
            "id": peer["id"], "zenoh_id": peer["zenoh_id"],
            "addresses": peer["addresses"], "interfaces": peer["interfaces"],
            "certificate_common_name": peer.get("certificate_common_name"),
            "classes": sorted(_classes_for_peer(data, peer["id"])),
            "transports": {name: peer_runtime(data, peer["id"], name)
                           for name in peer["transports"]},
        })
    omr = {
        "schema_version": 1, "role": data["omr"]["role"], "node_id": data["node"]["id"],
        "config_fingerprint": fingerprint(data), "interfaces": data["omr"]["interfaces"],
        "management_interfaces": data["omr"]["management_interfaces"],
        "discovery": data["omr"]["discovery"], "peers": peer_rows,
        "transports": data["omr"]["transports"],
        # congestion_control acts in the Zenoh Router only; the root OMR agent
        # validates a fixed set of class fields.
        "classes": [{"id": name, **{k: v for k, v in settings.items() if k != "congestion_control"}}
                    for name, settings in sorted(data["communication"]["classes"].items())],
    }
    files = {}
    for name, value in (("router.json5", router_config), ("session.json5", session_config),
                        ("native.json", native), ("omr.json", omr)):
        path = directory / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, indent=2) + "\n")
        temporary.chmod(0o600)
        temporary.replace(path)
        files[name] = str(path.resolve())
    compatible = [str(settings["port"]) for settings in data["communication"]["classes"].values()
                  if settings["transport"] == "mptcp"]
    environment = {
        "RMW_IMPLEMENTATION": "rmw_multipath_cpp",
        "ROS_DOMAIN_ID": str(data["node"]["ros_domain_id"]),
        "ZENOH_SESSION_CONFIG_URI": files["session.json5"],
        "ZENOH_ROUTER_CONFIG_URI": files["router.json5"],
        "ZENOH_ROUTER_CHECK_ATTEMPTS": "0",
        "RMW_MULTIPATH_POLICY_FILE": files["native.json"],
        "RMW_MULTIPATH_STRICT_LINKS": "1",
        "RMW_MULTIPATH_CLASS_LINKS": "1",
        "RMW_MULTIPATH_RELIABLE_COMPAT_CLASSES": ",".join(compatible),
    }
    # The control socket belongs only to the Router process.  It must not be
    # published in env.bash because ordinary ROS processes would otherwise
    # all try to bind the same path.  The launcher uses this private extension
    # to reconnect WAN links after a complete underlay outage while keeping
    # the local Unix transport and application sessions alive.
    router_environment = dict(environment)
    router_environment["RMW_MULTIPATH_ROUTER_CONTROL_SOCKET"] = socket_path + ".control"
    env_file = directory / "env.bash"
    env_file.write_text("unset ZENOH_CONFIG_OVERRIDE\n" + "".join(
        f"export {key}={shlex.quote(value)}\n" for key, value in environment.items()))
    env_file.chmod(0o600)
    files["env.bash"] = str(env_file.resolve())
    manifest = {
        "schema_version": 3, "config": data.get("_config_file"), "fingerprint": fingerprint(data),
        "node_id": data["node"]["id"], "router_id": router_config["id"], "local_socket": socket_path,
        "files": files, "environment": environment,
        "router_environment": router_environment, "wan_links": links,
        "peer_interfaces": peer_interfaces, "router_processes": 1,
        "local_relay_processes": 0, "shared_mpquic_connections_per_peer": 1,
    }
    path = directory / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    path.chmod(0o600)
    return manifest

