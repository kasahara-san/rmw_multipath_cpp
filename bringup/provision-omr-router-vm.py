#!/usr/bin/env python3
"""Provision one protected OpenMPTCProuter QEMU Router appliance.

Only a private LAN TAP is present at boot.  install-omr-links.py hot-plugs one
macvtap per approved physical Ethernet NIC and mirrors link carrier without
restarting QEMU or moving the host NIC.
"""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess


NAME = re.compile(r"[a-z][a-z0-9_.@-]{0,62}\Z")
IFNAME = re.compile(r"[A-Za-z0-9_.:-]{1,15}\Z")


def load(path):
    value = json.loads(Path(path).read_text())
    required = {"unit", "user", "base_image", "base_sha256", "state_directory",
                "bridge", "tap", "host_address", "guest_address", "lan_mac",
                "memory_mb", "cpus"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("invalid OMR Router VM profile")
    if not NAME.fullmatch(value["unit"]) or not value["unit"].endswith(".service"):
        raise ValueError("invalid service unit")
    for key in ("bridge", "tap"):
        if not IFNAME.fullmatch(value[key]): raise ValueError("invalid interface")
    host = ipaddress.IPv4Interface(value["host_address"])
    guest = ipaddress.IPv4Address(value["guest_address"])
    if guest not in host.network or guest == host.ip or host.network.prefixlen < 24:
        raise ValueError("invalid private OMR LAN")
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", value["lan_mac"]):
        raise ValueError("invalid LAN MAC")
    if not re.fullmatch(r"[0-9a-f]{64}", value["base_sha256"]):
        raise ValueError("invalid base image SHA256")
    if type(value["memory_mb"]) is not int or not 256 <= value["memory_mb"] <= 8192:
        raise ValueError("invalid memory size")
    if type(value["cpus"]) is not int or not 1 <= value["cpus"] <= 8:
        raise ValueError("invalid CPU count")
    return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(); profile = load(args.profile)
    if args.check: print(json.dumps(profile, indent=2)); return
    if os.geteuid(): raise PermissionError("OMR Router provisioning requires root once")
    user = pwd.getpwnam(profile["user"])
    source = Path(profile["base_image"]).resolve()
    if not source.is_file(): raise FileNotFoundError("OMR base image is missing")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != profile["base_sha256"]: raise ValueError("OMR base image checksum mismatch")
    for program in ("qemu-system-x86_64", "qemu-img", "ip"):
        if not shutil.which(program): raise RuntimeError("missing required program: " + program)
    state = Path(profile["state_directory"])
    state.mkdir(parents=True, exist_ok=True, mode=0o750)
    base = state / "base.qcow2"; runtime = state / "router.qcow2"
    monitor = state / "monitor.sock"; console = state / "console.log"
    owner = state / "profile.json"
    if owner.exists() and json.loads(owner.read_text()) != profile:
        raise FileExistsError("existing OMR Router deployment differs")
    if not base.exists():
        shutil.copyfile(source, base); base.chmod(0o440)
    if hashlib.sha256(base.read_bytes()).hexdigest() != profile["base_sha256"]:
        raise ValueError("installed OMR base image checksum mismatch")
    # The appliance user may read the immutable secret-bearing base but
    # cannot modify it; unrelated local users retain no access.
    os.chown(base, 0, user.pw_gid); base.chmod(0o440)
    if not runtime.exists():
        subprocess.run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2",
                        "-b", str(base), str(runtime)], check=True)
    for path in (state, runtime): os.chown(path, user.pw_uid, user.pw_gid)
    console.touch(exist_ok=True); os.chown(console, user.pw_uid, user.pw_gid)
    owner.write_text(json.dumps(profile, indent=2) + "\n"); owner.chmod(0o600)

    network = Path("/usr/local/libexec/rmw-multipath-omr-router-network")
    script = f'''#!/bin/sh
set -eu
bridge={profile["bridge"]}
tap={profile["tap"]}
case "${{1:-}}" in
 up)
  ip link show "$bridge" >/dev/null 2>&1 || ip link add "$bridge" type bridge
  ip address replace {profile["host_address"]} dev "$bridge"
  ip link set "$bridge" up
  ip link show "$tap" >/dev/null 2>&1 || ip tuntap add "$tap" mode tap user {user.pw_uid}
  ip link set "$tap" master "$bridge"
  ip link set "$tap" up
  ;;
 down)
  ip link del "$tap" 2>/dev/null || true
  ip address del {profile["host_address"]} dev "$bridge" 2>/dev/null || true
  ;;
 *) exit 2;;
esac
'''
    network.write_text(script); network.chmod(0o755)
    network_unit = f'''[Unit]
Description=RMW multipath OMR Router private LAN
After=network-online.target
Wants=network-online.target
Before={profile["unit"]}
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={network} up
ExecStop={network} down
[Install]
WantedBy=multi-user.target
'''
    net_unit = Path("/etc/systemd/system/rmw-multipath-omr-router-network.service")
    net_unit.write_text(network_unit); net_unit.chmod(0o644)
    command = (f"/usr/bin/qemu-system-x86_64 -enable-kvm -cpu host -m {profile['memory_mb']} "
               f"-smp {profile['cpus']} -nodefaults -no-reboot -nographic "
               f"-drive file={runtime},if=virtio,format=qcow2,cache=writeback "
               f"-netdev tap,id=lan,ifname={profile['tap']},script=no,downscript=no "
               f"-device virtio-net-pci,netdev=lan,mac={profile['lan_mac']} "
               f"-serial file:{console} -monitor unix:{monitor},server=on,wait=off")
    unit = f'''[Unit]
Description=OpenMPTCProuter appliance for rmw_multipath
Requires={net_unit.name}
After={net_unit.name}
[Service]
Type=simple
User={profile["user"]}
Group={profile["user"]}
ExecStart={command}
ExecStop=/bin/sh -c 'test ! -S {monitor} || printf "system_powerdown\\n" | /usr/bin/nc -U {monitor}'
TimeoutStopSec=15
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
'''
    unit_path = Path("/etc/systemd/system") / profile["unit"]
    if unit_path.exists() and unit_path.read_text() != unit:
        raise FileExistsError("existing OMR Router unit differs")
    unit_path.write_text(unit); unit_path.chmod(0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", net_unit.name], check=True)
    subprocess.run(["systemctl", "enable", "--now", profile["unit"]], check=True)
    print(json.dumps({"unit": profile["unit"], "monitor": str(monitor),
                      "guest_address": profile["guest_address"]}, indent=2))


if __name__ == "__main__":
    main()
