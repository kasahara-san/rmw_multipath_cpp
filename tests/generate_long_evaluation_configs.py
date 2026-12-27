#!/usr/bin/env python3
"""Generate temporary Router/RMW profiles for the long physical evaluation."""
import argparse
import copy
import json
from pathlib import Path

import json5

ROOT = Path(__file__).resolve().parents[1]


def rule(kind, name, ros_type, cls, source, destination):
    return {"kind": kind, "name": name, "type": ros_type, "class": cls,
            "from": source, "to": destination}


def communication(mode, priority_enabled, experiment):
    if experiment == "bag":
        classes = {
            "bag": {"priority": 4, "reliability": "reliable", "transport": mode, "queue_size": 8},
            "rpc": {"priority": 1, "reliability": "reliable", "transport": mode, "queue_size": 8},
        }
        rules = [rule("topic", "/multipath_long/bag", "sensor_msgs/msg/PointCloud2", "bag", "letnote-robot", "letnote-control")]
        rpc1 = rpc2 = "rpc"
    else:
        priorities = [1, 2, 4, 6] if priority_enabled else [4, 4, 4, 4]
        classes = {}
        for index, priority in enumerate(priorities, 1):
            transport = mode
            if mode == "mixed": transport = "mptcp" if index <= 2 else "mpquic"
            classes[f"class{index}"] = {"priority": priority, "reliability": "reliable",
                                         "transport": transport, "queue_size": 8}
        rules = [rule("topic", f"/multipath_long/class{index}", "std_msgs/msg/String", f"class{index}",
                      "letnote-robot", "letnote-control") for index in range(1, 5)]
        rpc1, rpc2 = "class1", "class2"
    rules += [
        rule("service", "/multipath_long/add", "example_interfaces/srv/AddTwoInts", rpc2,
             "letnote-control", "letnote-robot"),
        rule("action", "/multipath_long/fibonacci", "example_interfaces/action/Fibonacci", rpc2,
             "letnote-control", "letnote-robot"),
        rule("action", "/multipath_long/cancel_probe", "example_interfaces/action/Fibonacci", rpc1,
             "letnote-control", "letnote-robot"),
    ]
    return {"classes": classes, "rules": rules}


def normalized_base(path, side):
    data = json5.loads(Path(path).read_text())
    if side == "control":
        data["peers"][0]["addresses"] = ["192.168.50.10", "192.168.51.10", "192.168.62.10"]
        data["omr"]["interfaces"] = ["wlx020000000a01", "wlx020000000a02", "enp0s31f6"]
        data["omr"]["management_interfaces"] = ["wlp0s20f3"]
    else:
        data["peers"][0]["addresses"] = ["192.168.50.20", "192.168.51.20", "192.168.62.20"]
        data["omr"]["interfaces"] = ["enx020000000b01", "enx020000000b02", "enx020000000b03"]
        data["omr"]["management_interfaces"] = ["enp0s31f6"]
    return data


def direct_transport():
    """Queues sized for a large reliable sample plus simultaneous RPC traffic."""
    priorities = ("control", "real_time", "interactive_high", "interactive_low",
                  "data_high", "data", "data_low", "background")
    return {
        "unicast": {
            "max_links": 16,
            "open_timeout": 60000,
            "accept_timeout": 60000,
            "qos": {"enabled": True},
        },
        "link": {"tx": {
            "batch_size": 65535,
            "lease": 60000,
            "keep_alive": 2,
            "queue": {
                "size": {name: 16 for name in priorities},
                "congestion_control": {
                    "drop": {"wait_before_drop": 1000, "max_wait_before_drop_fragments": 500000},
                    "block": {"wait_before_close": 60000000},
                },
            },
        }},
        "shared_memory": {"enabled": False},
    }


def direct_configs(directory):
    addresses = {"wifi1": ("192.168.50.20", "192.168.50.10"),
                 "wifi2": ("192.168.51.20", "192.168.51.10"),
                 "rajant": ("192.168.62.20", "192.168.62.10")}
    native = {"schema_version": 1, "domain_map": [],
              "publishers": [{"name_regex": "^/multipath_long/.*", "priority": 1, "express": True}],
              "queries": [{"name_regex": "^/multipath_long/.*", "priority": 1, "express": True, "timeout_ms": 10000}]}
    for offset, (name, (control, robot)) in enumerate(addresses.items()):
        target = directory / "direct" / name; target.mkdir(parents=True, exist_ok=True); port = 28200 + offset
        for side, domain in (("control", 252), ("robot", 253)):
            policy = copy.deepcopy(native); policy["domain_map"] = [{"local": domain, "logical": 6262}]
            (target / f"{side}-native.json").write_text(json.dumps(policy, indent=2) + "\n")
            session = {"mode": "client", "connect": {"endpoints": [f"unixsock-stream//tmp/rmw-long-{side}.sock"]},
                       "listen": {"endpoints": []}, "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": False}},
                       "transport": direct_transport()}
            (target / f"{side}-session.json").write_text(json.dumps(session, indent=2) + "\n")
        control_router = {"id": "33333333333333333333333333333333", "mode": "router",
            "listen": {"endpoints": ["unixsock-stream//tmp/rmw-long-control.sock", f"tcp/{control}:{port}"]},
            "connect": {"endpoints": []}, "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": False}},
            "queries_default_timeout": 10000, "transport": direct_transport()}
        robot_router = {"id": "44444444444444444444444444444444", "mode": "router",
            "listen": {"endpoints": ["unixsock-stream//tmp/rmw-long-robot.sock"]},
            "connect": {"endpoints": [f"tcp/{control}:{port}"]},
            "scouting": {"multicast": {"enabled": False}, "gossip": {"enabled": False}},
            "queries_default_timeout": 10000, "transport": direct_transport()}
        (target / "control-router.json").write_text(json.dumps(control_router, indent=2) + "\n")
        (target / "robot-router.json").write_text(json.dumps(robot_router, indent=2) + "\n")


def generate(directory):
    directory.mkdir(parents=True, exist_ok=True)
    control = normalized_base(ROOT / "tests/fixtures/letnote-v3-control.json5", "control")
    robot = normalized_base(ROOT / "tests/fixtures/letnote-v3-robot.json5", "robot")
    variants = [("exp1-mptcp", "mptcp", True, "bag"), ("exp1-mpquic", "mpquic", True, "bag")]
    for mode in ("mptcp", "mpquic", "mixed"):
        for enabled in (False, True): variants.append((f"exp2-{mode}-{'on' if enabled else 'off'}", mode, enabled, "priority"))
    for name, mode, enabled, experiment in variants:
        for side, base in (("control", control), ("robot", robot)):
            data = copy.deepcopy(base); data["communication"] = communication(mode, enabled, experiment)
            path = directory / f"{name}-{side}.json5"; path.write_text(json.dumps(data, indent=2) + "\n")
            # Import only here so the generated files are checked by the production schema.
            from multipath.config import load
            load(path)
    direct_configs(directory)
    manifest = {"schema_version": 1, "variants": [x[0] for x in variants],
                "direct_paths": ["wifi1", "wifi2", "rajant"],
                "mixed_mapping": {"class1": "mptcp", "class2": "mptcp", "class3": "mpquic", "class4": "mpquic"}}
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--output", type=Path, required=True); args = parser.parse_args()
    print(json.dumps(generate(args.output.resolve()), indent=2))


if __name__ == "__main__": main()
