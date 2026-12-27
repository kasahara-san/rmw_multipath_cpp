"""rmw_zenoh-like configuration: optional sections, discovery order and pairing."""
import json
import json5
from pathlib import Path
import subprocess

import pytest

from multipath import onboarding
from multipath.config import (ConfigError, derived_zenoh_id, find_config, load, peer_classes,
                              validate)
from multipath.router import generate, router_id


ROOT = Path(__file__).parents[1]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("RMW_MULTIPATH_CONFIG_FILE", raising=False)
    monkeypatch.delenv("ROS_DOMAIN_ID", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("RMW_MULTIPATH_REPOSITORY", str(tmp_path / "repository"))


def test_empty_configuration_is_a_single_pc_router(tmp_path):
    data = validate({})
    assert data["peers"] == []
    assert data["node"]["role"] == "server"
    assert data["communication"]["unlisted"] == "allow"
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    assert router["connect"]["endpoints"] == []
    assert [value.split("/")[0] for value in router["listen"]["endpoints"]] == ["unixsock-stream"]


def test_empty_file_loads(tmp_path):
    path = tmp_path / "node.json5"
    path.write_text("")
    assert load(path)["schema_version"] == 3


def test_two_pc_configuration_needs_only_role_and_peer_id(tmp_path):
    data = validate({"node": {"id": "control", "role": "server"}, "peers": [{"id": "robot"}]})
    assert data["peers"][0]["zenoh_id"] == derived_zenoh_id("robot")
    assert data["peers"][0]["zenoh_id"] == router_id({"id": "robot"})
    assert peer_classes(data, "robot") == {"default"}
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    port = data["communication"]["classes"]["default"]["port"]
    wan = [value for value in router["listen"]["endpoints"] if not value.startswith("unixsock")]
    # MPQUIC with inherited reliability: reliable TCP lane plus best-effort UDP lane.
    assert sorted(value.split("/")[0] for value in wan) == ["tcp", "udp"]
    assert all(f":{port}?" in value for value in wan)
    acl = router["access_control"]
    assert acl["default_permission"] == "deny"
    subjects = {value["id"]: value for value in acl["subjects"]}
    assert subjects["robot"]["zids"] == [derived_zenoh_id("robot")]
    keys = {key for rule in acl["rules"] for key in rule["key_exprs"]}
    assert {"0/**", "0/**/@adv/**", "@ros2_lv/0/**"} <= keys  # @adv: Transient Local history
    assert router["qos"]["network"][0]["key_exprs"] == ["0/**", "0/**/@adv/**"]
    assert router["qos"]["network"][0]["overwrite"]["multipath_class"] == port
    native = json.loads(Path(manifest["files"]["native.json"]).read_text())
    assert native["publishers"][0]["name_regex"] == "^/.*$"
    assert native["queries"] == []


def test_router_side_connects_to_the_server(tmp_path):
    data = validate({"node": {"id": "robot", "role": "router"}, "peers": [{"id": "control"}]})
    router = json.loads(Path(generate(data, tmp_path)["files"]["router.json5"]).read_text())
    assert router["connect"]["endpoints"]


def test_peers_require_an_explicit_role():
    with pytest.raises(ConfigError, match="node.role is required"):
        validate({"peers": [{"id": "robot"}]})


def test_rules_keep_deny_by_default_and_cannot_mix_with_allow():
    example = load(ROOT / "tests/fixtures/minimal.json5")
    assert example["communication"]["unlisted"] == "deny"
    source = json.loads(json.dumps({k: v for k, v in example.items() if not k.startswith("_")}))
    source["communication"]["unlisted"] = "allow"
    with pytest.raises(ConfigError, match="cannot be combined"):
        validate(source)


def test_best_effort_default_class_is_rejected_for_allow_all():
    with pytest.raises(ConfigError, match="Services and Actions"):
        validate({"communication": {"classes": {"bulk": {
            "priority": 7, "reliability": "best_effort", "transport": "mpquic"}}}})


def test_domain_follows_ros_domain_id(monkeypatch):
    monkeypatch.setenv("ROS_DOMAIN_ID", "17")
    node = validate({})["node"]
    assert node["ros_domain_id"] == 17 and node["logical_domain"] == 17
    monkeypatch.setenv("ROS_DOMAIN_ID", "abc")
    with pytest.raises(ConfigError):
        validate({})


def test_mptcp_only_default_class_is_reliable():
    data = validate({"omr": {"transports": {"mpquic": {"enabled": False}}}})
    assert data["communication"]["classes"]["default"]["transport"] == "mptcp"
    assert data["communication"]["classes"]["default"]["reliability"] == "reliable"


def test_config_search_order(monkeypatch, tmp_path):
    assert find_config() is None
    user = tmp_path / "xdg" / "rmw_multipath" / "node.json5"
    user.parent.mkdir(parents=True)
    user.write_text("{}")
    assert find_config() == user.resolve()
    explicit = tmp_path / "other.json5"
    explicit.write_text("{}")
    monkeypatch.setenv("RMW_MULTIPATH_CONFIG_FILE", str(explicit))
    assert find_config() == explicit.resolve()
    assert find_config(str(user)) == user.resolve()
    monkeypatch.delenv("RMW_MULTIPATH_CONFIG_FILE")
    repository = tmp_path / "repository" / "config" / "node.json5"
    repository.parent.mkdir(parents=True)
    repository.write_text("{}")
    assert find_config() == repository.resolve()


def test_init_writes_into_the_repository_config_directory(monkeypatch, tmp_path):
    _host(monkeypatch, ["eno1", "wlx1"], ["eno1"], [])
    result = onboarding.init(node_id="control")
    target = tmp_path / "repository" / "config" / "node.json5"
    assert target.is_file()
    assert load(target)["node"]["id"] == "control"
    assert result["data_interfaces"] == ["wlx1"]


def test_cpp_runtime_uses_the_same_search_paths():
    source = (ROOT / "ros2_ws/src/rmw_multipath_cpp/default_runtime.cpp").read_text()
    assert "RMW_MULTIPATH_REPOSITORY_CONFIG" in source and "RMW_MULTIPATH_REPOSITORY" in source
    for path in ("/rmw_multipath/node.json5", "/rmw_multipath/config.yaml",
                 "/etc/rmw-multipath/node.json5", "/etc/ros/multipath/config.yaml"):
        assert path in source


def _host(monkeypatch, interfaces, management, addresses):
    monkeypatch.setattr(onboarding, "connected_interfaces", lambda: list(interfaces))
    monkeypatch.setattr(onboarding, "default_route_interfaces", lambda: list(management))
    monkeypatch.setattr(onboarding, "interface_addresses", lambda names: list(addresses))


def test_init_reserves_the_default_route_interface(monkeypatch, tmp_path):
    _host(monkeypatch, ["eno1", "wlx1", "wlx2"], ["eno1"], [])
    result = onboarding.init(tmp_path / "node.json5", node_id="control")
    data = load(tmp_path / "node.json5")
    # Every other NIC carries data, including NICs plugged in later.
    assert data["omr"]["interfaces"] == "auto"
    assert data["omr"]["management_interfaces"] == ["eno1"]
    assert result["data_interfaces"] == ["wlx1", "wlx2"]
    with pytest.raises(ConfigError, match="already exists"):
        onboarding.init(tmp_path / "node.json5")


def _pair_files(monkeypatch, tmp_path):
    _host(monkeypatch, ["wlx1"], ["eno1"], ["192.168.50.10"])
    control = tmp_path / "control.json5"
    robot = tmp_path / "robot.json5"
    onboarding.init(control, node_id="control")
    onboarding.init(robot, node_id="robot")
    return control, robot


def test_simultaneous_code_exchange_assigns_complementary_roles(monkeypatch, tmp_path):
    control, robot = _pair_files(monkeypatch, tmp_path)
    control_code = onboarding.pairing_code(str(control))
    robot_code = onboarding.pairing_code(str(robot))
    onboarding.add_peer(control_code, str(robot))
    onboarding.add_peer(robot_code, str(control))
    a, b = load(control), load(robot)
    assert {a["node"]["role"], b["node"]["role"]} == {"server", "router"}
    assert a["peers"][0]["id"] == "robot" and b["peers"][0]["id"] == "control"
    assert b["peers"][0]["addresses"] == ["192.168.50.10"]
    # Both generated Routers agree on the Zenoh ids and class port.
    assert a["peers"][0]["zenoh_id"] == router_id(b["node"])
    assert b["peers"][0]["zenoh_id"] == router_id(a["node"])
    generate(a, tmp_path / "a")
    generate(b, tmp_path / "b")


def test_sequential_pairing_follows_the_fixed_side(monkeypatch, tmp_path):
    control, robot = _pair_files(monkeypatch, tmp_path)
    source = json5.loads(control.read_text())
    source["node"]["role"] = "router"
    control.write_text(json.dumps(source))
    onboarding.add_peer(onboarding.pairing_code(str(control)), str(robot))
    onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
    assert load(control)["node"]["role"] == "router"
    assert load(robot)["node"]["role"] == "server"


def _set(path, **node):
    source = json5.loads(path.read_text())
    source["node"].update(node)
    path.write_text(json.dumps(source))


def test_robot_adopts_the_control_domain_in_either_order(monkeypatch, tmp_path):
    for control_first in (True, False):
        directory = tmp_path / str(control_first)
        directory.mkdir()
        control, robot = _pair_files(monkeypatch, directory)
        _set(control, role="server", ros_domain_id=0, logical_domain=0)
        _set(robot, ros_domain_id=10)          # its logical_domain defaults to 10
        steps = [(robot, control), (control, robot)]
        for source, target in (steps if control_first else steps[::-1]):
            onboarding.add_peer(onboarding.pairing_code(str(source)), str(target))
        assert load(robot)["node"]["logical_domain"] == 0
        assert load(robot)["node"]["ros_domain_id"] == 10
        assert load(control)["node"]["logical_domain"] == 0


def test_a_paired_robot_can_show_its_code_again(monkeypatch, tmp_path):
    control, robot = _pair_files(monkeypatch, tmp_path)
    _set(control, role="server")
    onboarding.add_peer(onboarding.pairing_code(str(control)), str(robot))
    onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
    # Re-pairing (e.g. after rebuilding the robot) uses the same code again.
    onboarding.add_peer(onboarding.pairing_code(str(robot)), str(control))
    assert [p["id"] for p in load(control)["peers"]] == ["robot"]
    other = tmp_path / "other.json5"
    onboarding.init(other, node_id="other")
    _set(other, role="server")
    with pytest.raises(ConfigError, match="exactly one server"):
        onboarding.add_peer(onboarding.pairing_code(str(other)), str(robot))


def test_two_fixed_servers_are_rejected(monkeypatch, tmp_path):
    control, robot = _pair_files(monkeypatch, tmp_path)
    for path in (control, robot):
        source = json5.loads(path.read_text())
        source["node"]["role"] = "server"
        path.write_text(json.dumps(source))
    with pytest.raises(ConfigError, match="both PCs"):
        onboarding.add_peer(onboarding.pairing_code(str(control)), str(robot))


def test_damaged_code_is_rejected():
    with pytest.raises(ConfigError):
        onboarding.decode_code("rmwmp1-not-base64!")
    with pytest.raises(ConfigError):
        onboarding.decode_code("something else")


def test_root_renderer_enrolls_the_default_class(tmp_path):
    source = {"node": {"id": "control", "role": "server"}, "peers": [{"id": "robot"}],
              "omr": {"interfaces": ["wlx1"], "management_interfaces": ["eno1"]}}
    data = validate(source)
    config = tmp_path / "node.json5"
    config.write_text(json.dumps(source))
    port = data["communication"]["classes"]["default"]["port"]
    delegation = tmp_path / "delegation.json"
    delegation.write_text(json.dumps({"schema_version": 1, "nodes": {"control": {
        "role": "server", "peers": {"robot": {"omr_shared": {
            "l2_profile": "/etc/omr/robot.json", "peer_status": "/run/omr/robot.json",
            "destination": "10.248.1.2", "local_address": "10.248.1.1", "ports": [port],
            "uplink_interface": "omr1", "gateway": "10.248.1.254", "route_table": 24001,
            "rule_priority": 14001, "mptcp": True}}}}}}))
    result = subprocess.run(["python3", str(ROOT / "bringup/render-root-v3.py"),
        "--config", str(config), "--output", str(tmp_path / "root"),
        "--omr-delegation", str(delegation)], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["backends"][0]["peer"] == "robot"


def test_router_without_configuration_runs_the_plain_zenoh_router(monkeypatch, tmp_path):
    from multipath import launcher
    calls = []
    monkeypatch.setenv("RMW_MULTIPATH_STRICT_LINKS", "1")
    monkeypatch.setattr(launcher, "_core_executable", lambda argv0: tmp_path / "rmw_zenohd_core")
    monkeypatch.setattr(launcher.os, "execve", lambda path, argv, env: calls.append((path, argv, env)))
    launcher.main(["run"])
    path, argv, environment = calls[0]
    assert path.endswith("rmw_zenohd_core") and argv == [path]
    assert not any(key.startswith("RMW_MULTIPATH_") for key in environment)


def test_cli_commands_without_configuration_explain_init(capsys):
    from multipath import launcher
    assert launcher.main(["validate"]) == 2
    assert "multipath init" in capsys.readouterr().err


def test_management_is_only_the_preferred_default_route(monkeypatch):
    routes = {"-4": [{"dev": "wlx1", "metric": 20600}, {"dev": "eno1", "metric": 100},
                     {"dev": "wlx2", "metric": 20601}], "-6": []}
    monkeypatch.setattr(onboarding, "_run_json", lambda command: routes[command[2]])
    assert onboarding.default_route_interfaces() == ["eno1"]


def test_only_connected_physical_interfaces_are_recorded(monkeypatch):
    monkeypatch.setattr(onboarding, "physical_interfaces", lambda: ["eno1", "wlx1", "wlx2", "wlx3"])
    rows = [
        {"ifname": "eno1", "flags": ["UP", "LOWER_UP"], "operstate": "UP",
         "addr_info": [{"local": "192.168.11.50"}]},
        {"ifname": "wlx1", "flags": ["UP", "LOWER_UP"], "operstate": "UP",
         "addr_info": [{"local": "192.168.50.246"}]},
        # associated but no DHCP lease yet: only a link-local address
        {"ifname": "wlx2", "flags": ["UP", "LOWER_UP"], "operstate": "UP",
         "addr_info": [{"local": "fe80::1"}]},
        # not associated
        {"ifname": "wlx3", "flags": ["NO-CARRIER", "UP"], "operstate": "DOWN", "addr_info": []},
        {"ifname": "docker0", "flags": ["UP", "LOWER_UP"], "operstate": "UP",
         "addr_info": [{"local": "172.17.0.1"}]},
    ]
    monkeypatch.setattr(onboarding, "_run_json", lambda command: rows)
    assert onboarding.connected_interfaces() == ["eno1", "wlx1"]
