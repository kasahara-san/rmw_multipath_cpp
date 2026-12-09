#!/usr/bin/env python3
"""Install the one-per-peer MPQUIC/MPTCP runtime in an enrolled OMR Router.

Secrets and the private ELF runtime are administrator inputs.  ROS users can
later select only the ports and transports delegated here; they cannot replace
executables, credentials, OMR interfaces, route tables, or peer addresses.
"""
import argparse
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
IFNAME = re.compile(r"[A-Za-z0-9_.:-]{1,15}\Z")


def protected(path, directory=False):
    path = Path(path)
    info = path.stat()
    if info.st_uid or info.st_mode & 0o077 or (directory and not path.is_dir()) or (
            not directory and not path.is_file()):
        raise PermissionError("root-owned protected input required: " + str(path))
    return path


def member(tar, name, data, mode):
    entry = tarfile.TarInfo(name)
    entry.size = len(data); entry.mode = mode; entry.uid = entry.gid = 0
    tar.addfile(entry, io.BytesIO(data))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid():
        raise PermissionError("OMR Router runtime enrollment requires root")
    settings = json.loads(protected(args.profile).read_text())
    required = {"l2_profile", "mqvpn_runtime", "ca_file", "psk_file",
                "server_name", "server_address", "udp_port", "tun", "subnet",
                "control_port", "scheduler", "congestion_control", "application",
                "mptcp"}
    if set(settings) != required:
        raise ValueError("invalid OMR Router runtime profile")
    runtime = protected(settings["mqvpn_runtime"], True)
    manifest = json.loads(protected(runtime/"RUNTIME.json").read_text())
    for name in ("launch", "program", "ld.so"):
        protected(runtime/name)
    ca = protected(settings["ca_file"]); psk = protected(settings["psk_file"])
    if not psk.read_text().strip() or any(c in psk.read_text().strip() for c in "\r\n"):
        raise ValueError("invalid protected MQVPN PSK")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,253}", settings["server_name"]):
        raise ValueError("invalid TLS server name")
    ipaddress.IPv4Address(settings["server_address"])
    subnet = ipaddress.IPv4Network(settings["subnet"])
    if subnet.prefixlen < 24 or subnet.is_link_local or subnet.is_loopback:
        raise ValueError("invalid narrow overlay subnet")
    for key in ("udp_port", "control_port"):
        if type(settings[key]) is not int or not 1024 <= settings[key] <= 65535:
            raise ValueError("invalid MQVPN port")
    if not IFNAME.fullmatch(settings["tun"]):
        raise ValueError("invalid TUN name")
    app = settings["application"]
    if set(app) != {"destination", "input_interface", "ports", "route_table", "rule_priority"}:
        raise ValueError("invalid application routing delegation")
    ipaddress.IPv4Address(app["destination"])
    if not IFNAME.fullmatch(app["input_interface"]):
        raise ValueError("invalid OMR LAN input")
    if (not isinstance(app["ports"], list) or not app["ports"] or len(app["ports"]) > 64 or
            len(set(app["ports"])) != len(app["ports"]) or
            any(type(p) is not int or not 1024 <= p <= 65535 for p in app["ports"])):
        raise ValueError("invalid delegated application ports")
    if any(type(app[k]) is not int or not 1000 <= app[k] <= 30000
           for k in ("route_table", "rule_priority")):
        raise ValueError("invalid application routing table/priority")
    mptcp = settings["mptcp"]
    if set(mptcp) != {"base_configuration", "base_configuration_source",
                      "server_port", "local_port_start", "local_port_end"}:
        raise ValueError("invalid MPTCP proxy delegation")
    if not re.fullmatch(r"/etc/multipath/[A-Za-z0-9_.-]+\.json", mptcp["base_configuration"]):
        raise ValueError("MPTCP base configuration must be an enrolled OMR file")
    base_source = protected(mptcp["base_configuration_source"])
    try:
        base_value = json.loads(base_source.read_text())
    except (OSError, ValueError) as error:
        raise ValueError("invalid protected MPTCP base configuration") from error
    if (set(base_value) != {"method", "password", "timeout", "no_delay"} or
            not isinstance(base_value["method"], str) or
            not isinstance(base_value["password"], str) or len(base_value["password"]) < 32 or
            type(base_value["timeout"]) is not int or base_value["timeout"] < 1 or
            type(base_value["no_delay"]) is not bool):
        raise ValueError("invalid protected MPTCP base configuration")
    if type(mptcp["server_port"]) is not int or not 1024 <= mptcp["server_port"] <= 65535:
        raise ValueError("invalid enrolled MPTCP server port")
    if not (1024 <= mptcp["local_port_start"] <= mptcp["local_port_end"] <= 65535 and
            mptcp["local_port_end"]-mptcp["local_port_start"] >= 63):
        raise ValueError("MPTCP proxy pool requires at least 64 ports")

    sys.path.insert(0, str(ROOT/"control"))
    from multipath.omr_links import Links, root_file
    links = Links(root_file(settings["l2_profile"], True))
    # The L2 reconciler rewrites its status every two seconds; a just
    # restarted reconciler or a VPN path change can leave a moment without
    # links, so wait briefly for a status that lists them.
    deadline = time.time() + 30
    while True:
        l2 = json.loads(root_file(links.settings["runtime_status"]).read_text())
        guest_interfaces = sorted({r["guest_interface"] for r in l2["links"]
                                   if r.get("carrier") and r.get("guest_interface")})
        if guest_interfaces or time.time() > deadline:
            break
        time.sleep(2)
    if not guest_interfaces or any(not IFNAME.fullmatch(name) for name in guest_interfaces):
        raise RuntimeError("no fresh enrolled OMR physical interface")

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for source, target in (
            ("omr-multipath-mqvpn", "etc/init.d/multipath-mqvpn"),
            ("omr-application-routing", "usr/libexec/rmw-multipath/application-routing"),
            ("omr-mptcp-flows", "usr/libexec/rmw-multipath/mptcp-flows"),
            ("omr-protocols", "usr/libexec/rmw-multipath/protocols"),
            ("omr-class-proxies", "etc/init.d/multipath-class-proxies")):
            member(tar, target, (ROOT/"bringup"/source).read_bytes(), 0o755)
        member(tar, "etc/multipath/mqvpn-ca.pem", ca.read_bytes(), 0o600)
        member(tar, "etc/multipath/mqvpn.psk", psk.read_bytes(), 0o600)
        member(tar, mptcp["base_configuration"].lstrip("/"), base_source.read_bytes(), 0o600)
        for path in runtime.rglob("*"):
            if not path.is_file():
                continue
            target = "usr/libexec/rmw-multipath/mqvpn-runtime/"+str(path.relative_to(runtime))
            member(tar, target, path.read_bytes(), 0o755 if os.access(path, os.X_OK) else 0o644)
        launcher = b'#!/bin/sh\nexec /usr/libexec/rmw-multipath/mqvpn-runtime/launch "$@"\n'
        member(tar, "usr/libexec/rmw-multipath/mqvpn-launch", launcher, 0o755)
    remote_backup = "/root/rmw-multipath-backup/router-runtime-"+str(time.time_ns())
    subprocess = __import__("subprocess")
    subprocess.run(links.ssh+["umask 077; mkdir -p "+remote_backup+
        "; cp /etc/config/multipath_mqvpn "+remote_backup+"/multipath_mqvpn 2>/dev/null || true; "
        "cp /etc/config/multipath "+remote_backup+"/multipath 2>/dev/null || true; "
        "cp -a /etc/multipath/class-proxies "+remote_backup+"/class-proxies 2>/dev/null || true; "
        "cp -a /var/run/multipath-class-proxies "+remote_backup+"/class-proxies-runtime 2>/dev/null || true"], check=True)
    subprocess.run(links.ssh+["tar -xf - -C /"], input=archive.getvalue(), check=True)

    q = shlex.quote
    new_mptcp_owner = (settings["application"]["destination"] + " " +
        settings["application"]["input_interface"] + " " +
        str(settings["mptcp"]["local_port_start"]) + " " +
        str(settings["mptcp"]["local_port_end"]) + " " + str(mptcp["server_port"]) + " " +
        settings["mptcp"]["base_configuration"])
    commands = ["set -e", "[ -f /etc/config/multipath ] || (umask 077; : > /etc/config/multipath)",
        "[ -f /etc/config/multipath_mqvpn ] || (umask 077; : > /etc/config/multipath_mqvpn)",
        "[ \"$(uci -q get multipath.peer_admission.tcp_port)\" = "+str(mptcp["server_port"])+" ]",
        "mkdir -p /var/run/multipath-application; "
        "touch /var/run/multipath-application/enrollment-maintenance",
        # A root administrator may expand or otherwise replace the delegated
        # application-port set. Release the old, narrowly owned routing rules
        # under the old UCI enrollment before writing the new enrollment. The
        # helper verifies ownership and fails closed if the resources belong
        # to anyone else.
        "if [ -x /usr/libexec/rmw-multipath/application-routing ] && "
        "[ -n \"$(uci -q get multipath.application.ports)\" ]; then "
        "printf '%s\\n' '{\"ports\":[]}' | RMW_MULTIPATH_ENROLLING=1 "
        "/usr/libexec/rmw-multipath/application-routing; fi",
        "rm -f /var/run/multipath-application/owner "
        "/var/run/multipath-application/signature /var/run/multipath-application/handles",
        # A previous, now idle root enrollment may have left only its owner
        # journal.  Replace that journal only after proving that no nft rules,
        # flow declarations, or delegated listeners remain.  Live/foreign
        # resources continue to fail closed.
        "if [ -f /etc/multipath/class-proxies/owner ] && "
        "[ \"$(cat /etc/multipath/class-proxies/owner)\" != "+q(new_mptcp_owner)+" ]; then "
        "! nft list table ip multipath_mptcp >/dev/null 2>&1; "
        "[ ! -s /etc/multipath/class-proxies/flows ]; "
        "! ss -H -lnt | awk -v a="+str(mptcp["local_port_start"])+" -v b="+str(mptcp["local_port_end"])+
        " '{n=split($4,p,\":\"); if(p[n]>=a && p[n]<=b)found=1} END{exit !found}'; "
        "for file in /etc/multipath/class-proxies/owner /etc/multipath/class-proxies/flows "
        "/etc/multipath/class-proxies/*.json; do [ ! -f \"$file\" ] || rm -f \"$file\"; done; "
        "for file in /var/run/multipath-class-proxies/signature /var/run/multipath-class-proxies/server "
        "/var/run/multipath-class-proxies/flows.*; do [ ! -f \"$file\" ] || rm -f \"$file\"; done; fi",
        "uci -q delete multipath_mqvpn || true",
        "uci set multipath_mqvpn.settings=settings", "uci set multipath_mqvpn.settings.enable=1",
        "uci set multipath_mqvpn.server=server",
        "uci set multipath_mqvpn.server.ip="+q(settings["server_address"]),
        "uci set multipath_mqvpn.server.port="+str(settings["udp_port"]),
        "uci set multipath_mqvpn.server.insecure=0",
        "uci set multipath_mqvpn.server.server_name="+q(settings["server_name"]),
        "uci set multipath_mqvpn.tls=tls", "uci set multipath_mqvpn.auth=auth",
        "uci set multipath_mqvpn.auth.key=\"$(cat /etc/multipath/mqvpn.psk)\"",
        "uci set multipath_mqvpn.interface=interface",
        "uci set multipath_mqvpn.interface.tun_name="+q(settings["tun"]),
        "uci set multipath_mqvpn.interface.log_level=warn",
        "uci set multipath_mqvpn.interface.pmtud=1",
        "uci set multipath_mqvpn.interface.kill_switch=0",
        "uci set multipath_mqvpn.interface.reconnect=1",
        "uci set multipath_mqvpn.interface.reconnect_interval=1",
        "uci set multipath_mqvpn.interface.route_via_server=0",
        "uci set multipath_mqvpn.interface.no_routes=1",
        "uci set multipath_mqvpn.control=control",
        "uci set multipath_mqvpn.control.control_port="+str(settings["control_port"]),
        "uci set multipath_mqvpn.control.control_addr=127.0.0.1",
        "uci set multipath_mqvpn.multipath=multipath",
        "uci set multipath_mqvpn.multipath.scheduler="+q(settings["scheduler"]),
        "uci set multipath_mqvpn.multipath.cc="+q(settings["congestion_control"]),
        "uci set multipath_mqvpn.multipath.auto_wan=0",
        "uci -q delete multipath_mqvpn.multipath.path || true"]
    commands += ["uci add_list multipath_mqvpn.multipath.path="+q(name) for name in guest_interfaces]
    commands += [
        "uci set multipath_mqvpn.reorder=reorder", "uci set multipath_mqvpn.reorder.enabled=1",
        "uci set multipath_mqvpn.advanced=advanced",
        "uci set multipath_mqvpn.multipath_extension=extension",
        "uci set multipath_mqvpn.multipath_extension.dscp_priority=1",
        "uci set multipath_mqvpn.multipath_extension.udp_gso=0",
        "uci set multipath.application=application_routing",
        "uci set multipath.application.destination="+q(app["destination"]),
        "uci set multipath.application.tun="+q(settings["tun"]),
        "uci set multipath.application.input_interface="+q(app["input_interface"]),
        "uci set multipath.application.ports="+q(" ".join(map(str, app["ports"]))),
        "uci set multipath.application.route_table="+str(app["route_table"]),
        "uci set multipath.application.rule_priority="+str(app["rule_priority"]),
        "uci set multipath.mptcp=mptcp",
        "uci set multipath.mptcp.base_configuration="+q(mptcp["base_configuration"]),
        "uci set multipath.mptcp.local_port_start="+str(mptcp["local_port_start"]),
        "uci set multipath.mptcp.local_port_end="+str(mptcp["local_port_end"]),
        "uci set multipath.protocol_control=protocol_control",
        "uci set multipath.protocol_control.enabled=1",
        "uci commit multipath_mqvpn", "uci commit multipath",
        "chmod 0600 /etc/config/multipath_mqvpn /etc/config/multipath /etc/multipath/mqvpn.psk /etc/multipath/mqvpn-ca.pem "+q(mptcp["base_configuration"]),
        "/etc/init.d/multipath-class-proxies enable",
        "/etc/init.d/multipath-mqvpn enable",
        "/etc/init.d/multipath-mqvpn restart",
        "rm -f /var/run/multipath-application/enrollment-maintenance"]
    subprocess.run(links.ssh+["sh -s"], input="\n".join(commands)+"\n", text=True, check=True)
    print(json.dumps({"installed": True, "shared_mpquic_processes": 1,
        "tun": settings["tun"], "paths": guest_interfaces,
        "program_sha256": manifest["program_sha256"], "backup": remote_backup}, indent=2))


if __name__ == "__main__":
    main()
