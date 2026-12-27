import json
from pathlib import Path
import subprocess

import json5

from multipath.config import validate


ROOT = Path(__file__).parents[1]


def test_production_renderer_delegates_mixed_transports_per_peer(tmp_path):
    source = json5.loads((ROOT / "tests/fixtures/multi-robot-control.json5").read_text())
    source["omr"]["interfaces"] = ["eth1", "eth2"]
    source["omr"]["management_interfaces"] = ["eth0"]
    for peer in source["peers"]:
        peer["transports"] = ["mptcp", "mpquic"]
    source["communication"]["classes"]["command"]["transport"] = "mptcp"
    source["omr"]["transports"] = {
        "mptcp": {"enabled": True},
        "mpquic": {"enabled": True},
    }
    data = validate(source)
    config = tmp_path / "config.json5"
    config.write_text(json.dumps(source))

    ports = sorted(value["port"] for value in data["communication"]["classes"].values())
    peers = {}
    for index, peer in enumerate(data["peers"], 1):
        peers[peer["id"]] = {"omr_shared": {
            "l2_profile": f"/etc/omr/{peer['id']}.json",
            "peer_status": f"/run/omr/{peer['id']}.json",
            "destination": f"10.248.{index}.2",
            "local_address": f"10.248.{index}.1",
            "ports": ports,
            "uplink_interface": f"omr{index}",
            "gateway": f"10.248.{index}.254",
            "route_table": 24000 + index,
            "rule_priority": 14000 + index,
            "mptcp": True,
            "protocol_control": {
                "peer_profile": f"/etc/omr/{peer['id']}-protocol.json",
                "peer_status": f"/run/omr/{peer['id']}-protocol.json",
            },
        }}
    delegation = tmp_path / "delegation.json"
    delegation.write_text(json.dumps({
        "schema_version": 1,
        "nodes": {"control": {"role": "server", "peers": peers}},
    }))
    output = tmp_path / "root"
    result = subprocess.run([
        "python3", str(ROOT / "bringup/render-root-v3.py"),
        "--config", str(config), "--output", str(output),
        "--omr-delegation", str(delegation),
    ], text=True, capture_output=True, check=True)
    summary = json.loads(result.stdout)

    assert summary["ownership"] == "OpenMPTCProuter"
    assert summary["host_managed_mqvpn"] is False
    assert {row["peer"] for row in summary["backends"]} == {"robot-a", "robot-b"}
    assert all(set(row["transports"]) == {"mptcp", "mpquic"} for row in summary["backends"])
    for row in summary["backends"]:
        profile = json.loads(Path(row["backend"]).read_text())
        assert "managed" not in profile
        assert profile["omr_shared"]["mptcp"] is True
        assert profile["omr_shared"]["role"] == "server"
        assert set(profile["modes"]) == {"mptcp", "mpquic"}
    agent = json.loads((output / "omr-agent.json").read_text())
    assert set(agent["nodes"]["control"]["peers"]) == {"robot-a", "robot-b"}
