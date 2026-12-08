#!/usr/bin/env python3
"""Provision one dedicated systemd-nspawn namespace for the OMR Server.

The source machine is copied once.  Existing machines, host default routes and
physical NIC ownership are never replaced.  Physical path children are added
later by install-server-l2.py from a separately reviewed root profile.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


NAME = re.compile(r"[a-z][a-z0-9_.-]{0,62}\Z")
IFNAME = re.compile(r"[A-Za-z0-9_.:-]{1,15}\Z")


def load(path):
    value = json.loads(Path(path).read_text())
    fields = {"machine", "source_machine", "bridge", "host_address",
              "container_address", "uplink_interface"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("invalid OMR Server container profile")
    for key in ("machine", "source_machine"):
        if not NAME.fullmatch(value[key]):
            raise ValueError("invalid machine name")
    for key in ("bridge", "uplink_interface"):
        if not IFNAME.fullmatch(value[key]):
            raise ValueError("invalid network interface")
    host = ipaddress.IPv4Interface(value["host_address"])
    container = ipaddress.IPv4Interface(value["container_address"])
    if (host.network != container.network or host.ip == container.ip or
            host.network.is_link_local or host.network.is_loopback or
            host.network.prefixlen < 24):
        raise ValueError("host and container require distinct addresses in a narrow private subnet")
    if not host.ip.is_private:
        raise ValueError("the OMR management bridge must be private")
    return value


def write_new_or_equal(path, content, mode=0o644):
    path = Path(path)
    if path.exists():
        if path.read_text() != content:
            raise FileExistsError(f"refusing to replace reviewed file: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    profile = load(args.profile)
    if args.check:
        print(json.dumps(profile, indent=2)); return
    if os.geteuid():
        raise PermissionError("OMR Server provisioning requires root once")
    for program in ("systemd-nspawn", "machinectl", "ip", "iptables"):
        if not shutil.which(program):
            raise RuntimeError("missing required program: " + program)

    machines = Path("/var/lib/machines")
    source = machines / profile["source_machine"]
    target = machines / profile["machine"]
    if not (source / "etc/os-release").is_file():
        raise FileNotFoundError("approved source machine is missing")
    marker = target / "etc/rmw-multipath-omr-server.json"
    if target.exists() and not marker.exists():
        raise FileExistsError("target machine exists without an ownership marker")
    if not target.exists():
        subprocess.run(["cp", "-a", "--reflink=auto", str(source), str(target)], check=True)
        (target / "etc/machine-id").write_text("")
        (target / "etc/hostname").write_text(profile["machine"] + "\n")
    elif json.loads(marker.read_text()) != profile:
        raise FileExistsError("existing OMR Server profile differs")

    init = target / "usr/lib/systemd/systemd"
    if not init.is_file():
        if not (target / "usr/bin/apt-get").is_file():
            raise RuntimeError("source machine has neither systemd nor apt-get")
        # The approved source may be a minimal MQVPN rootfs.  Add only the
        # normal container init/network tools; tunnel binaries are enrolled
        # separately and the host kernel remains the MPTCP implementation.
        shutil.copyfile("/etc/resolv.conf", target / "etc/resolv.conf")
        subprocess.run(["chroot", str(target), "/usr/bin/env",
                        "DEBIAN_FRONTEND=noninteractive", "apt-get", "update"], check=True)
        subprocess.run(["chroot", str(target), "/usr/bin/env",
                        "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
                        "--no-install-recommends", "systemd", "systemd-sysv", "dbus",
                        "iproute2", "nftables", "procps", "ca-certificates"], check=True)

    network = target / "etc/systemd/network/20-host0.network"
    network.parent.mkdir(parents=True, exist_ok=True)
    network.write_text("[Match]\nName=host0\n\n[Network]\nAddress=" +
                       profile["container_address"] + "\nGateway=" +
                       str(ipaddress.ip_interface(profile["host_address"]).ip) + "\n")
    network.chmod(0o644)
    subprocess.run(["systemctl", "--root=" + str(target), "enable", "systemd-networkd.service"],
                   capture_output=True, text=True)
    for unit in ("mqvpn.service", "mqvpn-server.service"):
        subprocess.run(["systemctl", "--root=" + str(target), "disable", unit],
                       capture_output=True, text=True)
    # The authenticated peer manager is allowed to add only its own narrow
    # admission chains.  Provision the parent table/chain once so it never
    # has to create or adopt an arbitrary firewall hook at runtime.
    firewall = target / "etc/rmw-multipath-omr-server.nft"
    write_new_or_equal(firewall, """table inet rmw_omr {
  chain input {
    type filter hook input priority 0; policy accept;
  }
  chain forward {
    type filter hook forward priority 0; policy drop;
    ct state established,related accept
  }
}
""")
    firewall_unit = target / "etc/systemd/system/rmw-omr-firewall.service"
    write_new_or_equal(firewall_unit, """[Unit]
Description=RMW multipath OMR Server enrolled firewall parent
Before=network.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/rmw-multipath-omr-server.nft
ExecStop=-/usr/sbin/nft delete table inet rmw_omr
[Install]
WantedBy=multi-user.target
""")
    subprocess.run(["systemctl", "--root=" + str(target), "enable",
                    "rmw-omr-firewall.service"], check=True)
    marker.write_text(json.dumps(profile, indent=2) + "\n"); marker.chmod(0o600)

    machine = profile["machine"]
    nspawn = ("[Exec]\nBoot=yes\nPrivateUsers=no\n"
              "Capability=CAP_NET_ADMIN CAP_NET_RAW\n\n[Network]\nBridge=" +
              profile["bridge"] + "\n")
    write_new_or_equal(Path("/etc/systemd/nspawn") / (machine + ".nspawn"), nspawn)

    script = f'''#!/bin/sh
set -eu
bridge={profile["bridge"]}
uplink={profile["uplink_interface"]}
address={profile["host_address"]}
subnet={ipaddress.ip_interface(profile["host_address"]).network}
case "${{1:-}}" in
 up)
  ip link show "$bridge" >/dev/null 2>&1 || ip link add "$bridge" type bridge
  ip address replace "$address" dev "$bridge"
  ip link set "$bridge" up
  sysctl -q -w net.ipv4.ip_forward=1
  iptables -C FORWARD -i "$bridge" -o "$uplink" -m comment --comment rmw-omr-server -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -i "$bridge" -o "$uplink" -m comment --comment rmw-omr-server -j ACCEPT
  iptables -C FORWARD -i "$uplink" -o "$bridge" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment rmw-omr-server -j ACCEPT 2>/dev/null || iptables -I FORWARD 1 -i "$uplink" -o "$bridge" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment rmw-omr-server -j ACCEPT
  iptables -t nat -C POSTROUTING -s "$subnet" -o "$uplink" -m comment --comment rmw-omr-server -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s "$subnet" -o "$uplink" -m comment --comment rmw-omr-server -j MASQUERADE
  ;;
 down)
  iptables -D FORWARD -i "$bridge" -o "$uplink" -m comment --comment rmw-omr-server -j ACCEPT 2>/dev/null || true
  iptables -D FORWARD -i "$uplink" -o "$bridge" -m conntrack --ctstate ESTABLISHED,RELATED -m comment --comment rmw-omr-server -j ACCEPT 2>/dev/null || true
  iptables -t nat -D POSTROUTING -s "$subnet" -o "$uplink" -m comment --comment rmw-omr-server -j MASQUERADE 2>/dev/null || true
  ip address del "$address" dev "$bridge" 2>/dev/null || true
  ;;
 *) exit 2;;
esac
'''
    helper = Path("/usr/local/libexec/rmw-multipath-omr-server-network")
    write_new_or_equal(helper, script, 0o755)
    net_unit = f'''[Unit]
Description=RMW multipath OMR Server management bridge
After=network-online.target
Wants=network-online.target
Before=systemd-nspawn@{machine}.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={helper} up
ExecStop={helper} down
[Install]
WantedBy=multi-user.target
'''
    unit_path = Path("/etc/systemd/system/rmw-multipath-omr-server-network.service")
    write_new_or_equal(unit_path, net_unit)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", unit_path.name], check=True)
    subprocess.run(["systemctl", "enable", "--now", f"systemd-nspawn@{machine}.service"], check=True)
    # The nspawn unit returns before the container's system bus is up.
    import time
    deadline = time.monotonic() + 60
    while subprocess.run(["systemctl", "-M", machine, "restart", "rmw-omr-firewall.service"],
                         capture_output=True).returncode:
        if time.monotonic() > deadline:
            raise RuntimeError("OMR Server container did not boot")
        time.sleep(1)
    print(json.dumps({"machine": machine, "unit": f"systemd-nspawn@{machine}.service",
                      "bridge": profile["bridge"], "created": True}, indent=2))


if __name__ == "__main__":
    main()
