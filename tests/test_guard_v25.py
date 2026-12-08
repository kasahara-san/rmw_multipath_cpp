from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_direct_router_context_recovery_is_narrow():
    """Only the directly connected Router's reserved context 0 may recover."""
    patch = (ROOT / "patches/zenoh-class-selection.patch").read_text()
    assert "None if nodeid == DEFAULT_NODE_ID" in patch
    assert "Some(face.zid)" in patch
    # Nonzero/indirect contexts retain the upstream rejection and diagnostics.
    assert "Received router declaration with unknown routing context id" in patch
    # Outbound context mapping deliberately keeps upstream's reserved 0
    # fallback; converting it to a graph index breaks payload routing.
    assert "None if context == 0" not in patch
    assert "source == net.idx.index() as NodeId" in patch
    assert "net.get_link_from_zid(sub)" in patch
    assert "tree_face.or(direct_face)" in patch


def test_current_guard_version_records_context_recovery():
    import json

    provenance = json.loads((ROOT / ".deps/zenoh-guard/PROVENANCE.json").read_text())
    assert provenance["guard_version"] == 25
    assert provenance["wire_encoding_changed"] is False
    assert "default context 0" in provenance["compatibility"]
    assert "verified direct face" in provenance["compatibility"]
    assert "recovers its native WAN peer transport atomically" in provenance["compatibility"]
    assert "configured WAN connector tasks can be retried" in provenance["compatibility"]


def test_class_recovery_preserves_peer_transport_while_rotating_links():
    source = (ROOT / "bringup/zenoh-classes.py").read_text()
    assert "let manager = runtime.manager().clone()" in source
    assert "manager.get_transports_unicast().await" in source
    assert "Rebuild that native unit atomically" in source
    assert "transport.close().await" in source
    assert "restored >= scheduled" in source
    assert "did not restore every class link" in source
    check = (ROOT / "ros2_ws/src/rmw_multipath_cpp/config_check.cpp").read_text()
    assert "classes ? 25u : 3u" in check
    assert "z_multipath_retry_wan_endpoints" in check


def test_wan_retry_is_deduplicated_and_skips_connected_locators():
    source = (ROOT / "bringup/prepare-zenoh-guard.py").read_text()
    assert "static WAN_RETRY_ACTIVE" in source
    assert "compare_exchange(false, true" in source
    assert "WAN_RETRY_ACTIVE.store(false" in source
    assert "endpoint.to_locator().to_string()" in source
    assert "connected.contains" in source
