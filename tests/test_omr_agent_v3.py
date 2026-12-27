import json
from pathlib import Path

import pytest

from multipath.config import load
from multipath.omr_agent import OMRAgent, backend_request, validate_intent
from multipath.router import generate
import multipath.omr_agent as omr_agent


ROOT = Path(__file__).parents[1]


def intent(tmp_path, example="minimal.json5"):
    manifest = generate(load(ROOT / "tests/fixtures" / example), tmp_path)
    return json.loads(Path(manifest["files"]["omr.json"]).read_text())


def enrollment(value):
    return {
        "schema_version": 1, "allowed_uids": [1000], "allowed_gid": 1000,
        "nodes": {
            value["node_id"]: {
                "role": value["role"], "interfaces": ["eth0", "eth1", *value["management_interfaces"]],
                "peers": {peer["id"]: {"backend_socket": f"/run/omr-{peer['id']}.sock",
                                          "transports": list(peer["transports"])}
                          for peer in value["peers"]},
            }
        },
    }


def test_intent_maps_each_peer_to_one_omr_request(tmp_path):
    value = intent(tmp_path, "multi-robot-control.json5")
    node, classes = validate_intent(value, enrollment(value))
    requests = [backend_request(value, peer, classes) for peer in value["peers"]]
    assert len(requests) == 2
    assert all(request["operation"] == "apply" for request in requests)
    assert all(set(request["classes"]) for request in requests)
    assert all(request["network"]["link_class_selection"] is True for request in requests)
    assert all({row["mode"] for row in request["classes"].values()} <= {"mptcp", "mpquic"}
               for request in requests)


def test_unenrolled_peer_and_interface_are_rejected(tmp_path):
    value = intent(tmp_path)
    allowed = enrollment(value)
    value["peers"][0]["id"] = "intruder"
    with pytest.raises(PermissionError, match="root-enrolled"):
        validate_intent(value, allowed)
    value = intent(tmp_path / "second")
    allowed = enrollment(value)
    value["interfaces"] = ["not-enrolled"]
    with pytest.raises(PermissionError, match="interface"):
        validate_intent(value, allowed)


def test_agent_applies_all_peers_and_reuses_committed_fingerprint(tmp_path, monkeypatch):
    value = intent(tmp_path / "generated", "multi-robot-control.json5")
    calls = []

    def fake_backend(path, request, timeout=180):
        calls.append((path, request["operation"]))
        return {"ok": True, "state": "APPLICATION_ROUTES_APPLIED",
                "flows": [{"process_running": True, "tun_exists": True,
                           "vpn": {"established": True}}]}

    monkeypatch.setattr(omr_agent, "_backend", fake_backend)
    agent = OMRAgent(enrollment(value), tmp_path / "state")
    result = agent.apply(value)
    assert result["state"] == "CONNECTED"
    assert [operation for _, operation in calls] == ["apply", "apply"]
    calls.clear()
    # An identical configuration performs a live status read, not a data-plane restart.
    assert agent.apply(value)["state"] == "CONNECTED"
    assert [operation for _, operation in calls] == ["status", "status"]


def test_agent_rejects_changed_intent_with_committed_fingerprint(tmp_path, monkeypatch):
    value = intent(tmp_path / "generated")
    calls = []

    def fake_backend(path, request, timeout=180):
        calls.append(request["operation"])
        return {"ok": True, "active": {"state": "APPLICATION_ROUTES_APPLIED"}}

    monkeypatch.setattr(omr_agent, "_backend", fake_backend)
    agent = OMRAgent(enrollment(value), tmp_path / "state")
    agent.apply(value)
    calls.clear()
    changed = json.loads(json.dumps(value))
    changed["classes"][0]["port"] = 29999
    with pytest.raises(PermissionError, match="fingerprint was reused"):
        agent.apply(changed)
    assert calls == []
    assert json.loads((tmp_path / "state" / "active-intent.json").read_text()) == value


def test_partial_transaction_releases_newly_changed_peer(tmp_path, monkeypatch):
    value = intent(tmp_path / "generated", "multi-robot-control.json5")
    calls = []

    def fake_backend(path, request, timeout=180):
        calls.append((path, request["operation"]))
        if request["operation"] == "apply" and "robot-b" in path:
            raise RuntimeError("simulated OMR failure")
        return {"ok": True, "state": "APPLICATION_ROUTES_APPLIED"}

    monkeypatch.setattr(omr_agent, "_backend", fake_backend)
    agent = OMRAgent(enrollment(value), tmp_path / "state")
    with pytest.raises(RuntimeError, match="simulated"):
        agent.apply(value)
    assert calls[-1][1] == "release"
    assert not (tmp_path / "state" / "active-intent.json").exists()


def test_identical_intent_is_reapplied_after_backend_restart(tmp_path, monkeypatch):
    value = intent(tmp_path / "generated")
    calls = []
    released = False

    def fake_backend(path, request, timeout=180):
        calls.append(request["operation"])
        if request["operation"] == "status" and released:
            return {"ok": True, "active": {"state": "RELEASED"}}
        return {"ok": True, "active": {"state": "APPLICATION_ROUTES_APPLIED"}}

    monkeypatch.setattr(omr_agent, "_backend", fake_backend)
    agent = OMRAgent(enrollment(value), tmp_path / "state")
    agent.apply(value)
    calls.clear()
    released = True
    agent.apply(value)
    assert calls == ["status", "apply"]


def test_request_sets_every_enabled_transport_even_if_no_class_uses_it(tmp_path):
    value = intent(tmp_path)
    node, classes = validate_intent(value, enrollment(value))
    for row in classes.values():
        row["transport"] = "mpquic"
    request = backend_request(value, value["peers"][0], classes)
    enabled = {name for name, row in value["transports"].items() if row["enabled"]}
    assert set(request["network"]["protocols"]) == enabled
    assert request["network"]["protocols"]["mptcp"]["congestion_control"] == \
        value["transports"]["mptcp"]["congestion_control"]
