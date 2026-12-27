import copy
import json
from pathlib import Path

import pytest
import json5

from multipath.config import ConfigError, expand_rules, load, peer_runtime, validate
from multipath.router import generate


ROOT = Path(__file__).parents[1]


def minimal():
    return load(ROOT / "tests/fixtures/minimal.json5")


def minimal_source():
    return json5.loads((ROOT / "tests/fixtures/minimal.json5").read_text())


def test_all_json5_examples_validate_and_generate(tmp_path):
    for source in sorted([*(ROOT / "examples").glob("*.json5"), *(ROOT / "tests/fixtures").glob("*.json5")]):
        data = load(source)
        output = tmp_path / source.stem
        manifest = generate(data, output)
        assert manifest["router_processes"] == 1
        assert manifest["local_relay_processes"] == 0
        assert Path(manifest["files"]["router.json5"]).is_file()


def test_session_uses_official_peer_gossip_and_loopback_p2p(tmp_path):
    manifest = generate(minimal(), tmp_path)
    session = json.loads(Path(manifest["files"]["session.json5"]).read_text())
    assert session["mode"] == "peer"
    assert session["scouting"]["gossip"]["enabled"] is True
    assert session["scouting"]["gossip"]["autoconnect"]["peer"] == ["peer"]
    assert session["listen"]["endpoints"] == ["tcp/127.0.0.1:0"]
    assert session["connect"]["endpoints"][0].startswith("unixsock-stream/")


def test_one_router_contains_local_and_wan_boundaries(tmp_path):
    manifest = generate(minimal(), tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    assert router["mode"] == "router"
    assert sum(value.startswith("unixsock-stream/") for value in router["listen"]["endpoints"]) == 1
    subjects = {value["id"]: value for value in router["access_control"]["subjects"]}
    assert subjects["local"]["link_protocols"] == ["unixsock-stream"]
    assert subjects["robot"]["zids"] == ["cd996a636a049b7cf64225fabb928f77"]
    assert router["access_control"]["default_permission"] == "deny"


def test_omr_application_addresses_are_used_for_host_zenoh_endpoints(tmp_path):
    data = load(ROOT / "tests/fixtures/letnote-v3-control.json5")
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    tcp = [value for value in router["listen"]["endpoints"] if value.startswith("tcp/")]
    assert tcp and all(value.startswith("tcp/10.249.0.1:") for value in tcp)
    subjects = {value["id"]: value for value in router["access_control"]["subjects"]}
    assert subjects["letnote-robot"]["interfaces"] == ["br-rmw-omrs"]


def test_class_tcp_lanes_bound_their_send_buffer(tmp_path):
    # The lane's next hop is the local OMR proxy: an autotuned send buffer
    # hides the bottleneck from Zenoh's drop congestion control.
    from multipath.router import LANE_SEND_BUFFER
    for name in ("letnote-v3-control.json5", "letnote-v3-robot.json5"):
        path = ROOT / "tests/fixtures" / name
        if not path.exists():
            continue
        manifest = generate(load(path), tmp_path / name.split("-")[-1][:5])
        router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
        lanes = [value for value in router["listen"]["endpoints"] + router["connect"]["endpoints"]
                 if value.startswith(("tcp/", "udp/"))]
        assert lanes
        for value in lanes:
            config = value.split("#", 1)[1].split(";")
            assert (f"so_sndbuf={LANE_SEND_BUFFER}" in config) == value.startswith("tcp/")


def test_started_fragmented_message_is_finished_until_the_lease(tmp_path):
    # Dropping a large message partway wastes the fragments already sent.
    manifest = generate(load(ROOT / "tests/fixtures/letnote-v3-robot.json5"), tmp_path / "r")
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    tx = router["transport"]["link"]["tx"]
    assert tx["queue"]["congestion_control"]["drop"]["max_wait_before_drop_fragments"] == tx["lease"] * 1000


def test_class_proxies_bound_their_socket_buffers():
    script = (ROOT / "bringup/omr-class-proxies").read_text()
    assert "--inbound-recv-buffer-size 65536" in script
    assert "--outbound-send-buffer-size 65536" in script


def test_mpquic_lanes_have_congestion_windows_of_their_own():
    # Every application TCP connection (one class lane) is one classified
    # stream: give it a window per path, as MPTCP gives each class connection.
    robot = (ROOT / "bringup/omr-multipath-mqvpn").read_text()
    assert "config_get_bool lane_cc multipath_extension lane_cc 1" in robot
    assert 'echo "LaneCongestionControl = $(_bool "$lane_cc")"' in robot
    server = (ROOT / "bringup/provision-omr-server.py").read_text()
    assert "DscpPriority = true\nLaneCongestionControl = true\n" in server
    build = (ROOT / "bringup/build-mqvpn-private.py").read_text()
    for patch in ("mqvpn-lane-cc.patch", "xquic-lane-cc.patch"):
        assert build.count(patch) == 3  # hashed, checked and applied
    xquic = (ROOT / "patches/xquic-lane-cc.patch").read_text()
    assert "+    int32_t lane_cc_on;" in xquic
    mqvpn = (ROOT / "patches/mqvpn-lane-cc.patch").read_text()
    assert "+    out->lane_cc_on = (in->dscp_priority && in->lane_cc) ? 1 : 0;" in mqvpn


def test_mpquic_tcp_lane_window_matches_the_mptcp_proxy_buffers():
    # The Hybrid TCP lane is a local queue in front of the QUIC stream: keep it
    # near the 64 KiB + 64 KiB the MPTCP class proxies hold (see test above).
    build = (ROOT / "bringup/build-mqvpn-private.py").read_text()
    assert build.count("mqvpn-tcp-lane-window.patch") == 3
    window = (ROOT / "patches/mqvpn-tcp-lane-window.patch").read_text()
    assert "+#  define MQVPN_LWIP_RCV_SCALE 1" in window
    assert "+      (98304u)" in window


def test_mpquic_loss_detection_state_is_kept_per_class():
    # DSCP classes are reordered against each other by the network on purpose:
    # spurious losses and queueing delay of one class must not slow the loss
    # detection of another (as with one TCP connection per class in MPTCP).
    build = (ROOT / "bringup/build-mqvpn-private.py").read_text()
    assert build.count("xquic-class-loss-state.patch") == 3
    patch = (ROOT / "patches/xquic-class-loss-state.patch").read_text()
    assert "+    xqc_packet_number_t         ctl_class_pkt_thresh[XQC_LOSS_CLASSES];" in patch
    assert "+            xqc_packet_number_t threshold = send_ctl->ctl_class_pkt_thresh[loss_class];" in patch
    assert "+                                        send_ctl->ctl_class_srtt[loss_class]);" in patch


def test_mpquic_class_lanes_are_spread_like_mptcp_subflows():
    # MinRTT sends a light class lane (pose, joint states) entirely down the
    # lowest-RTT path; MPTCP's default scheduler picks the subflow whose queue
    # drains first.  MPQUIC lanes use that rule (StreamLingerScheduler).
    robot = (ROOT / "bringup/omr-multipath-mqvpn").read_text()
    assert "config_get_bool stream_linger multipath_extension stream_linger 1" in robot
    assert 'echo "StreamLingerScheduler = $(_bool "$stream_linger")"' in robot
    server = (ROOT / "bringup/provision-omr-server.py").read_text()
    assert "LaneCongestionControl = true\nStreamLingerScheduler = true\n" in server
    build = (ROOT / "bringup/build-mqvpn-private.py").read_text()
    for patch in ("mqvpn-stream-linger-sched.patch", "xquic-stream-linger-sched.patch"):
        assert build.count(patch) == 3  # hashed, checked and applied
    xquic = (ROOT / "patches/xquic-stream-linger-sched.patch").read_text()
    assert "+    int32_t stream_sched_linger;" in xquic
    assert "+        uint64_t linger = queued * xqc_max(srtt, 1) / xqc_max(cwnd, 1);" in xquic
    mqvpn = (ROOT / "patches/mqvpn-stream-linger-sched.patch").read_text()
    assert "+    out->stream_sched_linger = (in->dscp_priority && in->stream_linger) ? 1 : 0;" in mqvpn


def test_mpquic_outer_dscp_override_is_bounded():
    robot = (ROOT / "bringup/omr-multipath-mqvpn").read_text()
    assert "config_get outer_dscp multipath_extension outer_dscp '-1'" in robot
    assert "-1|[0-9]|[1-5][0-9]|6[0-3]) ;;" in robot
    assert '[ "$outer_dscp" = -1 ] || echo "OuterDscp = $outer_dscp"' in robot


def test_mpquic_transport_class_override_is_bounded_and_default_off():
    robot = (ROOT / "bringup/omr-multipath-mqvpn").read_text()
    assert "config_get transport_class_dscp multipath_extension transport_class_dscp '-1'" in robot
    assert '[ "$transport_class_dscp" = -1 ] || echo "TransportClassDscp = $transport_class_dscp"' in robot
    mqvpn = (ROOT / "patches/mqvpn-transport-class-dscp.patch").read_text()
    assert "+    cfg->transport_class_dscp = -1;" in mqvpn


def test_auto_peer_interface_never_invents_an_omr_internal_host_acl(tmp_path):
    data = minimal()
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    subjects = {value["id"]: value for value in router["access_control"]["subjects"]}
    assert "interfaces" not in subjects["robot"]


def test_network_qos_matches_upstream_schema_and_acl_keeps_replies(tmp_path):
    manifest = generate(minimal(), tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    assert all("reply" not in row["messages"] for row in router["qos"]["network"])
    assert any("reply" in row["messages"] for row in router["access_control"]["rules"])


def test_network_qos_uses_only_local_class_metadata(tmp_path):
    data = load(ROOT / "tests/fixtures/letnote-v3-control.json5")
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    overwrites = [row["overwrite"] for row in router["qos"]["network"]]
    expected = {row["port"] for row in data["communication"]["classes"].values()}
    assert {row["multipath_class"] for row in overwrites} == expected
    assert all("multipath_ordered" not in row for row in overwrites)


def test_best_effort_class_has_reliable_graph_and_udp_payload_lanes(tmp_path):
    data = load(ROOT / "tests/fixtures/letnote-v3-control.json5")
    manifest = generate(data, tmp_path)
    state = [row for row in manifest["wan_links"] if row["class"] == "state"]
    assert {(row["protocol"], row["endpoint"].split("?", 1)[1].split("#", 1)[0])
            for row in state} == {("tcp", "prio=3;rel=1"), ("udp", "prio=3;rel=0")}


def test_class_router_disables_independent_tx_batch_reservations(tmp_path):
    manifest = generate(load(ROOT / "tests/fixtures/letnote-v3-control.json5"), tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    assert router["transport"]["link"]["tx"]["queue"]["batching"]["enabled"] is False


def test_shared_mpquic_is_one_overlay_per_peer_not_one_per_class(tmp_path):
    data = validate(minimal_source())
    manifest = generate(data, tmp_path)
    omr = json.loads(Path(manifest["files"]["omr.json"]).read_text())
    assert list(omr["peers"][0]["transports"]).count("mpquic") == 1
    assert len({row["endpoint"].split(":")[0] for row in manifest["wan_links"]}) >= 1
    assert len({settings["port"] for settings in data["communication"]["classes"].values()}) == 2
    assert set(omr["peers"][0]["classes"]) == set(data["communication"]["classes"])


def test_pair_runtime_is_symmetric_across_roles():
    server = load(ROOT / "tests/fixtures/letnote-v3-control.json5")
    router = load(ROOT / "tests/fixtures/letnote-v3-robot.json5")
    for transport in ("mpquic", "mptcp"):
        left = peer_runtime(server, "letnote-robot", transport)
        right = peer_runtime(router, "letnote-control", transport)
        assert left["subnet"] == right["subnet"]
        assert left["local_address"] == right["peer_address"]
        assert left["peer_address"] == right["local_address"]
        assert left["interface"] == right["interface"]


def test_action_expands_to_all_five_ros_interfaces():
    data = load(ROOT / "tests/fixtures/letnote-v3-control.json5")
    expanded = [r for r in expand_rules(data) if r["name"].startswith("/multipath_test/fibonacci/")]
    assert {r["name"].rsplit("/", 1)[-1] for r in expanded} == {
        "send_goal", "cancel_goal", "get_result", "feedback", "status"
    }
    assert sum(r["kind"] == "service" for r in expanded) == 3
    assert sum(r["kind"] == "topic" for r in expanded) == 2


def test_mptcp_best_effort_requires_two_explicit_acknowledgements():
    data = minimal_source()
    data["communication"]["classes"]["telemetry"]["transport"] = "mptcp"
    with pytest.raises(ConfigError, match="MPTCP is reliable"):
        validate(data)
    data["communication"]["classes"]["telemetry"]["allow_reliable_compatibility"] = True
    with pytest.raises(ConfigError, match="MPTCP is reliable"):
        validate(data)
    data["omr"]["transports"]["mptcp"]["reliable_compatibility"] = True
    validate(data)


def test_unknown_and_machine_specific_fields_are_rejected():
    data = minimal_source()
    data["unexpected"] = True
    with pytest.raises(ConfigError, match="unsupported configuration fields"):
        validate(data)
    data = minimal_source()
    data["communication"]["classes"]["reliable"]["port"] = 30000
    with pytest.raises(ConfigError, match="unsupported class reliable fields"):
        validate(data)


def test_multi_robot_has_distinct_overlays_and_acl_subjects(tmp_path):
    data = load(ROOT / "tests/fixtures/multi-robot-control.json5")
    subnets = {peer_runtime(data, peer["id"], "mpquic")["subnet"] for peer in data["peers"]}
    assert len(subnets) == 2
    manifest = generate(data, tmp_path)
    router = json.loads(Path(manifest["files"]["router.json5"]).read_text())
    subjects = {item["id"] for item in router["access_control"]["subjects"]}
    assert {"local", "robot-a", "robot-b"} <= subjects


def test_visualization_section_is_not_part_of_this_package():
    data = minimal()
    data["visualization"] = {"heatmap": {"enabled": False}}
    with pytest.raises(ConfigError):
        validate(data)
