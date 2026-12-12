import json

import pytest

from multipath.addressing import Addresses


MAC = "02:00:00:00:0a:01"
UUID = "1d68f265-ae33-4f8d-8e68-5407ab51cb5b"


def make(tmp_path):
    return Addresses(dict(include=["wan*"], networkmanager_autoconnect=True),
                     tmp_path, tmp_path/"hook")


def test_records_active_profile_and_enables_autoconnect(tmp_path):
    instance = make(tmp_path)
    calls = []

    def read(argv):
        calls.append(argv)
        if argv[:3] == ["nmcli", "-g", "GENERAL.STATE,GENERAL.NM-MANAGED,GENERAL.CON-UUID"]:
            return "100 (connected)\nyes\n" + UUID + "\n"
        if argv[:4] == ["nmcli", "-g", "connection.autoconnect", "connection"]:
            return "no\n"
        return ""

    instance.read = read
    instance.networkmanager(dict(ifname="wan0", address=MAC))
    assert json.loads((tmp_path/"networkmanager-profiles.json").read_text()) == {MAC: UUID}
    assert ["nmcli", "connection", "modify", "uuid", UUID,
            "connection.autoconnect", "yes"] in calls


def test_reappearing_device_uses_only_saved_profile(tmp_path):
    (tmp_path/"networkmanager-profiles.json").write_text(json.dumps({MAC: UUID}))
    instance = make(tmp_path)
    calls = []

    def read(argv):
        calls.append(argv)
        if argv[:3] == ["nmcli", "-g", "GENERAL.STATE,GENERAL.NM-MANAGED,GENERAL.CON-UUID"]:
            return "30 (disconnected)\nyes\n--\n"
        if argv[:4] == ["nmcli", "-g", "connection.autoconnect", "connection"]:
            return "yes\n"
        return ""

    instance.read = read
    instance.networkmanager(dict(ifname="wan0", address=MAC))
    assert ["nmcli", "--wait", "0", "connection", "up", "uuid", UUID,
            "ifname", "wan0"] in calls


def test_autoconnect_setting_is_strict_boolean(tmp_path):
    with pytest.raises(ValueError, match="networkmanager_autoconnect"):
        Addresses(dict(include=["wan*"], networkmanager_autoconnect="yes"),
                  tmp_path, tmp_path/"hook")


def test_wired_only_leaves_wifi_and_its_default_route_alone(tmp_path, monkeypatch):
    """Robot PC: the OMR VM bridges wired NICs only, so its Wi-Fi is never a data NIC."""
    from multipath import addressing
    instance = Addresses(dict(include=["*"], data_never_default=True, wired_only=True,
                              management_interfaces=["eth0"]), tmp_path, tmp_path/"hook")
    monkeypatch.setattr(addressing, "wireless", lambda name: name.startswith("wl"))
    monkeypatch.setattr(addressing, "cellular", lambda name: False)
    calls = []

    def read(argv):
        calls.append(argv)
        if argv[:2] == ["ip", "-j"]:
            return json.dumps([dict(ifname="eth0"), dict(ifname="wlp1"), dict(ifname="enx1")])
        if argv[:3] == ["ip", "-4", "-j"]:
            return json.dumps([dict(dev="eth0", metric=100), dict(dev="wlp1", metric=600)])
        return ""

    instance.read = read
    monkeypatch.setattr(addressing.Path, "exists", lambda self: True)
    assert not instance.eligible("wlp1") and instance.eligible("enx1")
    instance.keep_default_route_off_data([dict(dev="eth0"), dict(dev="wlp1")], {"eth0"})
    assert not any("modify" in argv for argv in calls)
