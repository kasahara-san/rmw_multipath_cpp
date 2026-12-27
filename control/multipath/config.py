"""Load the one user-facing JSON5 file and derive deterministic runtime values.

The file contains intent.  Interface addresses, internal ports, DSCP values and
overlay subnets are derived here so they are not duplicated in user configs.

Every section is optional.  An empty file is a valid single-PC configuration,
and a two-PC configuration only needs ``node.role`` and the peer ids.  Without
``communication.rules`` all ROS traffic of the logical domain is exchanged with
the configured peers, as with rmw_zenoh.  Listing rules switches the WAN
boundary to deny-by-default.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket

import json5


class ConfigError(ValueError):
    pass


PRIORITY_DSCP = {1: 46, 2: 34, 3: 26, 4: 18, 5: 0, 6: 8, 7: 1}
TRANSPORTS = {"mptcp", "mpquic"}
# Addresses inside OMR that `multipath omr` gives the control PC (OMR Server
# bridge) and every robot (OMR Router bridge) unless node.json5 sets them.
SERVER_APPLICATION_ADDRESS = "10.249.0.1"
ROUTER_APPLICATION_ADDRESS = "10.200.0.1"
RELIABILITIES = {"reliable", "best_effort", "inherit"}
KINDS = {"topic", "service", "action"}
POLICIES = {"allow", "deny"}
DEFAULT_CLASS = "default"
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
ROS_NAME = re.compile(r"/(?:[A-Za-z_][A-Za-z0-9_]*)(?:/[A-Za-z_][A-Za-z0-9_]*)*\Z")
ROS_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_]*/(?:msg|srv|action)/[A-Za-z][A-Za-z0-9_]*\Z")


def repository_root():
    """Root of the rmw_multipath_cpp checkout this package was built from.

    RMW_MULTIPATH_REPOSITORY overrides it.  An installed package reads the
    path recorded at build time; the source tree finds itself.
    """
    override = os.environ.get("RMW_MULTIPATH_REPOSITORY")
    if override:
        return Path(override).expanduser()
    try:
        from ._source import SOURCE_ROOT
        return Path(SOURCE_ROOT)
    except ImportError:
        pass
    root = Path(__file__).resolve().parents[2]
    if (root / "control" / "multipath").is_dir() and (root / "multipath").is_file():
        return root
    return None


def repository_config_path():
    """Default node file: <repository>/config/node.json5 (ignored by Git)."""
    root = repository_root()
    return root / "config" / "node.json5" if root else None


def user_config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "rmw_multipath" / "node.json5"


def default_config_path():
    """Where `multipath init` writes when no output is given."""
    return repository_config_path() or user_config_path()


SYSTEM_CONFIG_PATH = Path("/etc/rmw-multipath/node.json5")


def config_search_paths():
    """Configuration lookup order shared with the C++ RMW (default_runtime.cpp)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    repository = repository_config_path()
    return [
        *([repository] if repository else []),
        user_config_path(),                             # earlier default, still read
        Path(base) / "rmw_multipath" / "config.yaml",  # earlier name, still read
        SYSTEM_CONFIG_PATH,
        Path("/etc/ros/multipath/config.yaml"),        # earlier name, still read
    ]


def find_config(explicit=None):
    """Return the configuration path a Router or ROS process would use.

    ``None`` means that no file exists; the Router then behaves exactly like
    the upstream rmw_zenoh Router.
    """
    value = explicit or os.environ.get("RMW_MULTIPATH_CONFIG_FILE")
    if value:
        return Path(value).expanduser().resolve()
    for candidate in config_search_paths():
        if candidate.is_file():
            return candidate.resolve()
    return None


def derived_zenoh_id(node_id):
    """Deterministic Zenoh id of a Router whose configuration omits router_id."""
    value = int.from_bytes(hashlib.sha256(("rmw-multipath-router\0" + node_id).encode()).digest()[:16], "big")
    return format(value or 1, "x")


def default_node_id():
    name = re.sub(r"[^a-z0-9_-]+", "-", socket.gethostname().split(".")[0].lower()).strip("-_")
    if not name or not name[0].isalpha():
        name = "node-" + name
    return name[:64].rstrip("-_") or "node"


def _environment_domain():
    value = os.environ.get("ROS_DOMAIN_ID", "").strip()
    if not value:
        return 0
    if not value.isdigit() or int(value) >= 2**32 - 1:
        raise ConfigError("ROS_DOMAIN_ID must be a non-negative integer")
    return int(value)


def _object(value, name, allowed, required=()):
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be an object")
    unknown = set(value) - set(allowed)
    missing = set(required) - set(value)
    if unknown:
        raise ConfigError(f"unsupported {name} fields: {', '.join(sorted(unknown))}")
    if missing:
        raise ConfigError(f"missing {name} fields: {', '.join(sorted(missing))}")
    return value


def _identifier(value, name):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ConfigError(f"invalid {name}")
    return value


def _positive_number(value, name, *, minimum=0, maximum=None):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= minimum:
        raise ConfigError(f"invalid {name}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"invalid {name}")
    return value


def load(path):
    path = Path(path).expanduser().resolve()
    try:
        text = path.read_text()
        data = json5.loads(text) if text.strip() else {}
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot read JSON5 configuration {path}: {error}") from error
    result = validate(data)
    result["_config_file"] = str(path)
    return result


SSH_USER = re.compile(r"[a-z_][a-z0-9_.-]{0,31}\Z")


def _peer_ssh(value, peer_id):
    """peers[].ssh: how the control PC reaches a robot to set up its OMR Router.

    Written by `multipath pair add` from the robot's pairing code; it holds
    only a user, a host and the robot's repository path, never a command."""
    _object(value, f"peer {peer_id} ssh", {"user", "host", "repository"}, {"user", "host"})
    if not isinstance(value["user"], str) or not SSH_USER.fullmatch(value["user"]):
        raise ConfigError(f"invalid ssh user for peer {peer_id}")
    if not isinstance(value["host"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:%-]{0,252}", value["host"]):
        raise ConfigError(f"invalid ssh host for peer {peer_id}")
    if "repository" in value and (not isinstance(value["repository"], str) or
            not re.fullmatch(r"/[A-Za-z0-9_./+-]{0,4095}", value["repository"])):
        raise ConfigError(f"invalid repository path for peer {peer_id}")


def validate(source):
    data = copy.deepcopy(source)
    if not isinstance(data, dict):
        raise ConfigError("configuration must be an object")
    config_file = data.pop("_config_file", None)
    _object(data, "configuration", {
        "schema_version", "node", "peers", "zenoh", "omr", "communication",
        "monitoring", "security",
    })
    data.setdefault("schema_version", 3)
    if data["schema_version"] != 3:
        raise ConfigError("schema_version must be 3")

    peers = data.setdefault("peers", [])
    if not isinstance(peers, list):
        raise ConfigError("peers must be a list")
    node = _object(data.setdefault("node", {}), "node", {
        "id", "role", "ros_domain_id", "logical_domain", "router_id", "align_robot_domains",
    })
    node.setdefault("id", default_node_id())
    _identifier(node["id"], "node id")
    if "role" not in node:
        if peers:
            raise ConfigError('node.role is required with peers: use "server" on one PC and "router" '
                              'on the other (`multipath pair` sets it automatically)')
        node["role"] = "server"
    if node["role"] not in {"server", "router"}:
        raise ConfigError("node.role must be server or router")
    # Like rmw_zenoh, an unspecified domain follows ROS_DOMAIN_ID.  The wire
    # (logical) domain defaults to the same value; set it only when two PCs
    # use different local ROS_DOMAIN_ID values.
    node.setdefault("ros_domain_id", _environment_domain())
    node.setdefault("logical_domain", node["ros_domain_id"])
    for key in ("ros_domain_id", "logical_domain"):
        if type(node[key]) is not int or not 0 <= node[key] < 2**32 - 1:
            raise ConfigError(f"invalid node.{key}")
    if type(node.get("align_robot_domains", False)) is not bool:
        raise ConfigError("node.align_robot_domains must be true or false")
    if node.get("align_robot_domains") and node["role"] != "server":
        raise ConfigError("node.align_robot_domains belongs on the control PC (node.role server)")
    if "router_id" in node and (not isinstance(node["router_id"], str) or
            not re.fullmatch(r"[0-9a-f]{1,32}", node["router_id"])):
        raise ConfigError("node.router_id must be a lowercase hexadecimal Zenoh id")

    peer_ids = set()
    for index, peer in enumerate(peers):
        _object(peer, f"peers[{index}]", {
            "id", "zenoh_id", "certificate_common_name", "addresses", "namespaces",
            "transports", "interfaces", "overlay_slot", "mpquic_udp_port",
            "application_address", "ssh",
        }, {"id"})
        peer_id = _identifier(peer["id"], "peer id")
        if peer_id == node["id"] or peer_id in peer_ids:
            raise ConfigError("peer ids must be unique and different from node.id")
        peer_ids.add(peer_id)
        # The peer Router derives its Zenoh id from its node id unless it sets
        # node.router_id, so the id is only needed in that case.
        peer.setdefault("zenoh_id", derived_zenoh_id(peer_id))
        if not isinstance(peer["zenoh_id"], str) or not re.fullmatch(r"[0-9a-f]{1,32}", peer["zenoh_id"]):
            raise ConfigError(f"invalid Zenoh id for peer {peer_id}")
        if "certificate_common_name" in peer and (not isinstance(peer["certificate_common_name"], str) or
                not 1 <= len(peer["certificate_common_name"]) <= 253):
            raise ConfigError(f"invalid certificate common name for peer {peer_id}")
        peer.setdefault("transports", ["mpquic", "mptcp"])
        if (not isinstance(peer["transports"], list) or not peer["transports"] or
                set(peer["transports"]) - TRANSPORTS or len(peer["transports"]) != len(set(peer["transports"]))):
            raise ConfigError(f"invalid transports for peer {peer_id}")
        peer.setdefault("addresses", [])
        if not isinstance(peer["addresses"], list):
            raise ConfigError(f"peer {peer_id} addresses must be a list")
        for address in peer["addresses"]:
            try:
                ipaddress.ip_address(address)
            except ValueError as error:
                raise ConfigError(f"invalid address for peer {peer_id}") from error
        peer.setdefault("interfaces", "auto")
        interfaces = peer["interfaces"]
        if interfaces != "auto" and (not isinstance(interfaces, list) or
                any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", item)
                    for item in interfaces)):
            raise ConfigError(f"invalid interfaces for peer {peer_id}")
        peer.setdefault("namespaces", [])
        if not isinstance(peer["namespaces"], list) or any(
                not isinstance(value, str) or not ROS_NAME.fullmatch(value) for value in peer["namespaces"]):
            raise ConfigError(f"invalid namespaces for peer {peer_id}")
        if "overlay_slot" in peer and (type(peer["overlay_slot"]) is not int or
                not 0 <= peer["overlay_slot"] < 8192):
            raise ConfigError(f"invalid overlay_slot for peer {peer_id}")
        if "ssh" in peer:
            _peer_ssh(peer["ssh"], peer_id)
        if "mpquic_udp_port" in peer and (type(peer["mpquic_udp_port"]) is not int or
                not 1024 <= peer["mpquic_udp_port"] <= 65535):
            raise ConfigError(f"invalid mpquic_udp_port for peer {peer_id}")
        if "application_address" in peer:
            try:
                address = ipaddress.ip_address(peer["application_address"])
            except ValueError as error:
                raise ConfigError(f"invalid application address for peer {peer_id}") from error
            if (not isinstance(address, ipaddress.IPv4Address) or address.is_link_local or
                    address.is_loopback or address.is_multicast or address.is_unspecified):
                raise ConfigError(f"invalid application address for peer {peer_id}")

    zenoh = _object(data.setdefault("zenoh", {}), "zenoh", {
        "local_socket", "queries_default_timeout_ms", "shared_memory", "multicast_scouting",
    })
    zenoh.setdefault("local_socket", "auto")
    if zenoh["local_socket"] != "auto" and (not isinstance(zenoh["local_socket"], str) or
            not Path(zenoh["local_socket"]).is_absolute()):
        raise ConfigError("zenoh.local_socket must be auto or an absolute path")
    zenoh.setdefault("queries_default_timeout_ms", 600000)
    if type(zenoh["queries_default_timeout_ms"]) is not int or not 1000 <= zenoh["queries_default_timeout_ms"] <= 3600000:
        raise ConfigError("invalid Zenoh query timeout")
    for key, default in (("shared_memory", False), ("multicast_scouting", False)):
        zenoh.setdefault(key, default)
        if type(zenoh[key]) is not bool:
            raise ConfigError(f"zenoh.{key} must be boolean")

    omr = _object(data.setdefault("omr", {}), "omr", {
        "role", "interfaces", "management_interfaces", "discovery", "transports",
        "overlay_ipv4", "control_socket", "server", "state_directory",
        "application_address",
    })
    omr.setdefault("role", node["role"])
    if omr["role"] != node["role"]:
        raise ConfigError("omr.role must match node.role; server election is not automatic")
    omr.setdefault("interfaces", "auto")
    omr.setdefault("management_interfaces", [])
    for key in ("interfaces", "management_interfaces"):
        value = omr[key]
        if value != "auto" and (not isinstance(value, list) or any(
                not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", item) for item in value)):
            raise ConfigError(f"invalid omr.{key}")
    omr.setdefault("discovery", "multicast")
    if omr["discovery"] not in {"multicast", "static"}:
        raise ConfigError("omr.discovery must be multicast or static")
    if omr["discovery"] == "static" and not all(peer["addresses"] for peer in peers):
        raise ConfigError("static discovery requires at least one address for every peer")
    if "application_address" in omr:
        try:
            address = ipaddress.ip_address(omr["application_address"])
        except ValueError as error:
            raise ConfigError("invalid omr.application_address") from error
        if (not isinstance(address, ipaddress.IPv4Address) or address.is_link_local or
                address.is_loopback or address.is_multicast or address.is_unspecified):
            raise ConfigError("invalid omr.application_address")
    if any("application_address" in peer for peer in peers) != ("application_address" in omr):
        raise ConfigError("omr.application_address and every peer application_address must be specified together")
    omr.setdefault("overlay_ipv4", "10.248.0.0/15")
    try:
        overlay = ipaddress.ip_network(omr["overlay_ipv4"])
    except ValueError as error:
        raise ConfigError("invalid omr.overlay_ipv4") from error
    if not isinstance(overlay, ipaddress.IPv4Network) or overlay.prefixlen > 16 or not overlay.is_private:
        raise ConfigError("omr.overlay_ipv4 must be a private IPv4 /16 or larger network")
    omr.setdefault("control_socket", "/run/rmw-multipath/omr.sock")
    if not isinstance(omr["control_socket"], str) or not Path(omr["control_socket"]).is_absolute():
        raise ConfigError("omr.control_socket must be absolute")
    transports = _object(omr.setdefault("transports", {}), "omr.transports", TRANSPORTS)
    defaults = {
        "mpquic": {"enabled": True, "scheduler": "wlb", "congestion_control": "bbr2"},
        "mptcp": {"enabled": True, "scheduler": "default", "congestion_control": "cubic"},
    }
    for name in TRANSPORTS:
        value = _object(transports.setdefault(name, {}), f"omr.transports.{name}", {
            "enabled", "scheduler", "congestion_control", "reliable_compatibility",
        })
        for key, default in defaults[name].items():
            value.setdefault(key, default)
        value.setdefault("reliable_compatibility", False)
        if type(value["enabled"]) is not bool or type(value["reliable_compatibility"]) is not bool:
            raise ConfigError(f"invalid flags for {name}")
        for key in ("scheduler", "congestion_control"):
            if not isinstance(value[key], str) or not re.fullmatch(r"[a-z0-9_-]{1,32}", value[key]):
                raise ConfigError(f"invalid {name} {key}")

    communication = _object(data.setdefault("communication", {}), "communication", {
        "defaults", "classes", "rules", "unlisted",
    })
    defaults = _object(communication.setdefault("defaults", {}), "communication.defaults", {"class"})
    rules = communication.setdefault("rules", [])
    if not isinstance(rules, list):
        raise ConfigError("communication.rules must be a list")
    # Without rules every ROS entity crosses the WAN (rmw_zenoh behavior).
    # Explicit rules keep the original deny-by-default boundary.
    communication.setdefault("unlisted", "deny" if rules else "allow")
    if communication["unlisted"] not in POLICIES:
        raise ConfigError('communication.unlisted must be "allow" or "deny"')
    if communication["unlisted"] == "allow" and rules:
        raise ConfigError('communication.unlisted "allow" cannot be combined with rules yet; '
                          "remove the rules or list every WAN entity")
    if "classes" not in communication:
        transport = next(name for name in ("mpquic", "mptcp") if transports[name]["enabled"]) \
            if any(value["enabled"] for value in transports.values()) else None
        if transport is None:
            raise ConfigError("at least one of omr.transports.mpquic/mptcp must be enabled")
        # "inherit" keeps each publisher's ROS reliability on MPQUIC.  MPTCP
        # is a byte stream, so its default class is reliable.
        communication["classes"] = {DEFAULT_CLASS: {
            "priority": 5, "transport": transport,
            "reliability": "inherit" if transport == "mpquic" else "reliable"}}
    classes = communication["classes"]
    if not isinstance(classes, dict) or not classes:
        raise ConfigError("communication.classes must not be empty")
    if "class" not in defaults:
        if len(classes) == 1:
            defaults["class"] = next(iter(classes))
        elif DEFAULT_CLASS in classes:
            defaults["class"] = DEFAULT_CLASS
        elif communication["unlisted"] == "allow":
            raise ConfigError("communication.defaults.class is needed: name the class that carries "
                              "the topics not listed in rules (one of " + ", ".join(sorted(classes)) + ")")
    used_ports = set()
    for offset, (name, settings) in enumerate(sorted(classes.items())):
        _identifier(name, "communication class")
        _object(settings, f"class {name}", {
            "priority", "reliability", "transport", "express", "maximum_frequency_hz",
            "bandwidth_limit_mbps", "queue_size", "timeout_ms", "allow_reliable_compatibility",
            "congestion_control",
        }, {"priority", "reliability", "transport"})
        if type(settings["priority"]) is not int or settings["priority"] not in PRIORITY_DSCP:
            raise ConfigError(f"invalid priority for class {name}")
        if settings["reliability"] not in RELIABILITIES:
            raise ConfigError(f"invalid reliability for class {name}")
        if settings["transport"] not in TRANSPORTS or not transports[settings["transport"]]["enabled"]:
            raise ConfigError(f"unavailable transport for class {name}")
        settings.setdefault("express", settings["priority"] <= 2)
        if type(settings["express"]) is not bool:
            raise ConfigError(f"invalid express flag for class {name}")
        for key in ("maximum_frequency_hz", "bandwidth_limit_mbps"):
            if key in settings:
                _positive_number(settings[key], f"{name}.{key}")
        # What the sending Router does when this class's queue is full.  block
        # keeps every message but, if the path stays full for wait_before_close,
        # Zenoh closes the whole peer transport (all classes).  drop discards
        # the newest message instead.  Independent of reliability (retransmission
        # on the channel); the default keeps the earlier coupling.
        settings.setdefault("congestion_control",
                            "block" if settings["reliability"] == "reliable" else "drop")
        if settings["congestion_control"] not in {"block", "drop"}:
            raise ConfigError(f'class {name}: congestion_control must be "block" or "drop"')
        settings.setdefault("queue_size", 2)
        if type(settings["queue_size"]) is not int or not 1 <= settings["queue_size"] <= 16:
            raise ConfigError(f"invalid queue_size for class {name}")
        settings.setdefault("allow_reliable_compatibility", False)
        if type(settings["allow_reliable_compatibility"]) is not bool:
            raise ConfigError(f"invalid compatibility flag for class {name}")
        if settings["transport"] == "mptcp" and settings["reliability"] != "reliable" and not (
                settings["allow_reliable_compatibility"] and transports["mptcp"]["reliable_compatibility"]):
            raise ConfigError(f"class {name}: MPTCP is reliable; explicitly enable reliable compatibility at both class and transport")
        settings["port"] = 28000 + offset
        settings["dscp"] = PRIORITY_DSCP[settings["priority"]]
        if settings["port"] in used_ports:
            raise ConfigError("internal port allocation collision")
        used_ports.add(settings["port"])
    if len(classes) > 128:
        raise ConfigError("at most 128 communication classes are supported")
    if "class" in defaults and defaults["class"] not in classes:
        raise ConfigError("communication.defaults.class does not exist")
    if (communication["unlisted"] == "allow" and
            classes[defaults["class"]]["reliability"] == "best_effort"):
        raise ConfigError("the class of unlisted traffic also carries Services and Actions; "
                          'use "reliable" or "inherit"')

    identities = {node["id"], *peer_ids}
    seen = set()
    for index, rule in enumerate(rules):
        _object(rule, f"rule {index}", {
            "kind", "name", "type", "class", "from", "to", "allow", "bidirectional", "timeout_ms",
        }, {"kind", "name", "type", "from", "to"})
        if rule["kind"] not in KINDS or not isinstance(rule["name"], str) or not ROS_NAME.fullmatch(rule["name"]):
            raise ConfigError(f"invalid ROS interface in rule {index}")
        type_kind = {"topic": "msg", "service": "srv", "action": "action"}[rule["kind"]]
        if not isinstance(rule["type"], str) or not ROS_TYPE.fullmatch(rule["type"]) or f"/{type_kind}/" not in rule["type"]:
            raise ConfigError(f"invalid ROS type in rule {index}")
        rule.setdefault("class", defaults.get("class"))
        if rule["class"] not in classes:
            raise ConfigError(f"unknown class in rule {index}")
        if rule["from"] not in identities or rule["to"] not in identities or rule["from"] == rule["to"]:
            raise ConfigError(f"invalid endpoints in rule {index}")
        if node["id"] not in {rule["from"], rule["to"]}:
            raise ConfigError(f"rule {index} does not involve this node")
        rule.setdefault("allow", True)
        rule.setdefault("bidirectional", rule["kind"] in {"service", "action"})
        if type(rule["allow"]) is not bool or type(rule["bidirectional"]) is not bool:
            raise ConfigError(f"invalid rule flags in rule {index}")
        if rule["kind"] in {"service", "action"} and classes[rule["class"]]["reliability"] == "best_effort":
            raise ConfigError(f"RPC rule {index} requires a reliable or inherited class")
        if "timeout_ms" in rule and (type(rule["timeout_ms"]) is not int or not 1 <= rule["timeout_ms"] <= 3600000):
            raise ConfigError(f"invalid timeout in rule {index}")
        identity = (rule["kind"], rule["name"], rule["from"], rule["to"])
        if identity in seen:
            raise ConfigError(f"duplicate communication rule {index}")
        seen.add(identity)

    monitoring = _object(data.setdefault("monitoring", {}), "monitoring", {
        "enabled", "interval_seconds", "history_database",
    })
    monitoring.setdefault("enabled", True)
    monitoring.setdefault("interval_seconds", 2.0)
    if type(monitoring["enabled"]) is not bool:
        raise ConfigError("monitoring.enabled must be boolean")
    _positive_number(monitoring["interval_seconds"], "monitoring.interval_seconds", maximum=60)

    _object(data.setdefault("security", {}), "security", {
        "ca_file", "certificate_file", "private_key_file", "peer_state_directory",
    })
    _check_runtime_allocations(data)
    if config_file is not None:
        data["_config_file"] = config_file
    return data


def _pair_key(local_id, peer_id, transport):
    return "\0".join((*sorted((local_id, peer_id)), transport)).encode()


def peer_runtime(data, peer_id, transport):
    if transport not in TRANSPORTS:
        raise ConfigError("unknown transport")
    peer = next((item for item in data["peers"] if item["id"] == peer_id), None)
    if peer is None or transport not in peer["transports"]:
        raise ConfigError(f"peer {peer_id} does not enable {transport}")
    digest = hashlib.sha256(_pair_key(data["node"]["id"], peer_id, transport)).digest()
    slot = peer.get("overlay_slot", int.from_bytes(digest[:2], "big") % 8192)
    base = ipaddress.ip_network(data["omr"]["overlay_ipv4"])
    # Split the default /15 into transport-specific /16 ranges, then /29 peers.
    # MQVPN reserves enough addresses for its server, clients and control plane.
    halves = list(base.subnets(new_prefix=min(16, max(base.prefixlen, 16))))
    selected = halves[0 if transport == "mpquic" else min(1, len(halves) - 1)]
    subnet = ipaddress.ip_network((int(selected.network_address) + slot * 8, 29))
    server_address = str(subnet.network_address + 1)
    router_address = str(subnet.network_address + 2)
    local_is_server = data["node"]["role"] == "server"
    token = hashlib.sha256(_pair_key(data["node"]["id"], peer_id, "tun")).hexdigest()[:8]
    return {
        "subnet": str(subnet),
        "local_address": server_address if local_is_server else router_address,
        "peer_address": router_address if local_is_server else server_address,
        "interface": ("mpq" if transport == "mpquic" else "omt") + token,
        "udp_port": peer.get("mpquic_udp_port", 40000 + int.from_bytes(digest[2:4], "big") % 20000),
    }


def _check_runtime_allocations(data):
    seen = {"mpquic": set(), "mptcp": set()}
    ports = set()
    for peer in data["peers"]:
        for transport in peer["transports"]:
            runtime = peer_runtime(data, peer["id"], transport)
            if runtime["subnet"] in seen[transport]:
                raise ConfigError(f"overlay collision for peer {peer['id']}; set a unique overlay_slot")
            seen[transport].add(runtime["subnet"])
            if transport == "mpquic":
                if runtime["udp_port"] in ports:
                    raise ConfigError(f"MPQUIC port collision for peer {peer['id']}; set a unique mpquic_udp_port")
                ports.add(runtime["udp_port"])


def expand_rules(data):
    """Expand one ROS Action into its three Services and two Topics, and a
    bidirectional Topic into one rule per direction.

    Services and Actions always carry their replies; `bidirectional` (their
    default) does not let the other PC call them."""
    result = []
    topics = {(rule["name"], rule["from"], rule["to"]) for rule in data["communication"]["rules"]
              if rule["kind"] == "topic"}
    for rule in data["communication"]["rules"]:
        if not rule["allow"]:
            continue
        if rule["kind"] != "action":
            result.append(copy.deepcopy(rule))
            # A rule written for the reverse direction (even allow: false) wins.
            if (rule["kind"] == "topic" and rule["bidirectional"] and
                    (rule["name"], rule["to"], rule["from"]) not in topics):
                result.append(dict(copy.deepcopy(rule), **{"from": rule["to"], "to": rule["from"]}))
            continue
        base = {key: copy.deepcopy(value) for key, value in rule.items() if key not in {"kind", "name", "type"}}
        action_type = rule["type"].replace("/action/", "/srv/")
        for suffix in ("send_goal", "cancel_goal", "get_result"):
            result.append(dict(base, kind="service", name=f"{rule['name']}/_action/{suffix}", type=action_type))
        topic_type = rule["type"].replace("/action/", "/msg/")
        for suffix in ("feedback", "status"):
            # Feedback and status are emitted by the Action server.
            result.append(dict(base, kind="topic", name=f"{rule['name']}/_action/{suffix}", type=topic_type,
                               **{"from": rule["to"], "to": rule["from"]}))
    return result


def allows_unlisted(data):
    """True when every ROS entity of the logical domain crosses the WAN."""
    return data["communication"]["unlisted"] == "allow"


def peer_classes(data, peer_id):
    """Communication classes that carry traffic between this node and one peer."""
    if allows_unlisted(data):
        return {data["communication"]["defaults"]["class"]}
    return {rule["class"] for rule in expand_rules(data)
            if peer_id in {rule["from"], rule["to"]}}


def fingerprint(data):
    public = {key: value for key, value in data.items() if not key.startswith("_")}
    return hashlib.sha256(json.dumps(public, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

