"""Shared steps of `multipath omr` (control PC) and `multipath omr-router` (robot).

Both commands derive every root profile from the user's node.json5 and call
the individually reviewed installers in bringup/.  A rerun keeps what is
already installed and running with the same profile; a profile that changed
because node.json5 changed is backed up and replaced, and its service is
restarted.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
BRINGUP = ROOT / "bringup"

# OpenMPTCProuter release used for the robot's OMR Router (the same build
# the control PC's OMR Server pairs with).  The image is fetched once and its
# checksum is pinned here.
OMR_IMAGE = {
    "url": ("https://download.openmptcprouter.com/release/v0.65-6.18/x86_64/targets/x86/64/"
            "openmptcprouter-v0.65-6.18-r0%2B37738-3c3a415069-x86-64-generic-ext4-combined.qcow2"),
    "file": "openmptcprouter-v0.65-6.18-r0+37738-3c3a415069-x86-64-generic-ext4-combined.qcow2",
    "sha256": "57d5b4d9b616248d9c46290d0c64fa4036e2b140635d9f764cbb1d4d454eb5bf",
}

CREDENTIALS = Path("/etc/rmw-multipath/credentials")
RUNTIME = Path("/usr/local/libexec/rmw-multipath")
CACHE = Path("/var/cache/rmw-multipath")
DELEGATION = Path("/etc/rmw-multipath/omr-delegation.json")
MPTCP_PORT = 65281
PEER_HTTPS_PORT = 29991


def write(path, value, mode=0o600):
    """Write a root profile atomically; return True when the content changed."""
    path = Path(path)
    text = value if isinstance(value, str) else json.dumps(value, indent=2) + "\n"
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".pending")
    old = os.umask(0o077)
    try:
        pending.write_text(text)
    finally:
        os.umask(old)
    pending.chmod(mode)
    pending.replace(path)
    return True


def run(*argv, **kwargs):
    print("+", " ".join(str(a) for a in argv), flush=True)
    return subprocess.run([str(a) for a in argv], check=True, **kwargs)


def step(script, profile, *extra):
    run(sys.executable, BRINGUP / script, "--profile", profile, *extra)


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def normalized(value):
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, list):
        items = [normalized(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
    return value


INSTALLED_CODE = Path("/var/lib/rmw-multipath-install")


def code_digest():
    """Digest of the programs the installers copy (bringup/, control/multipath/)."""
    digest = hashlib.sha256()
    for path in sorted([*BRINGUP.iterdir(), *(ROOT / "control/multipath").glob("*.py")]):
        if path.is_file() and path.suffix not in (".pyc", ".md"):
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


# Ubuntu packages, by role.  `multipath setup` / `pair add` install what is
# missing with sudo; `multipath omr` / `omr-router` (already root) do it again.
PACKAGES = {
    None: ["ros-humble-zenoh-cpp-vendor", "python3-colcon-common-extensions", "python3-json5",
           "patchelf", "build-essential", "cmake", "git", "openssh-client"],
    "server": ["libevent-dev", "debootstrap", "systemd-container", "avahi-autoipd"],
    "router": ["qemu-system-x86", "qemu-utils", "netcat-openbsd", "avahi-autoipd", "openssh-server"],
}


def missing_packages(role=None):
    """Packages of PACKAGES[None] (and of ROLE) that dpkg does not report as installed."""
    wanted = PACKAGES[None] + (PACKAGES.get(role, []) if role else [])
    missing = []
    for name in dict.fromkeys(wanted):
        p = subprocess.run(["dpkg-query", "-W", "-f=${Status}", name],
                           capture_output=True, text=True)
        if p.returncode or "install ok installed" not in p.stdout:
            missing.append(name)
    return missing


def ensure_packages(role):
    """Install missing packages (as root), refreshing the package lists once if needed."""
    missing = missing_packages(role)
    if not missing:
        return
    print("~ installing missing packages: " + " ".join(missing), flush=True)
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    command = ["apt-get", "install", "-y", "--no-install-recommends", *missing]
    if subprocess.run(command, env=env).returncode:
        subprocess.run(["apt-get", "update"], env=env)
        if subprocess.run(command, env=env).returncode:
            raise SystemExit("ERROR: could not install " + " ".join(missing) +
                             "; check the apt sources (ROS 2 Humble packages come from packages.ros.org)")


def data_interfaces(omr, wired_only=False):
    """(patterns for the root services, data NICs present now).

    With omr.interfaces "auto" every physical NIC except the management NICs
    carries data, including NICs plugged in later: the services get the
    pattern "*" (they only ever take physical NICs).  An explicit list stays
    exactly that list."""
    if omr["interfaces"] != "auto":
        return list(omr["interfaces"]), list(omr["interfaces"])
    management = set(omr["management_interfaces"])
    present = []
    for path in sorted(Path("/sys/class/net").iterdir()):
        if path.name in management or not (path / "device").exists():
            continue
        if (path / "type").read_text().strip() != "1":   # Ethernet-like only
            continue
        if "DEVTYPE=wwan" in (path / "uevent").read_text().split() or \
                int((path / "flags").read_text(), 16) & 0x80:   # cellular modem / IFF_NOARP
            continue
        if wired_only and (path / "wireless").exists():
            continue
        present.append(path.name)
    return ["*"], present


def ensure_data_nics(interfaces):
    """Data NICs must never take the default route (SSH/Internet stay on management).

    NetworkManager profiles are fixed in place; a NIC outside NetworkManager
    that holds a default route is reported, because it cannot be fixed safely."""
    for name in interfaces:
        connection = subprocess.run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", name],
                                    capture_output=True, text=True).stdout.strip()
        if connection:
            values = subprocess.run(["nmcli", "-g", "ipv4.never-default,ipv6.method,ipv6.never-default",
                                     "connection", "show", connection],
                                    capture_output=True, text=True).stdout.split()
            ipv4, method, ipv6 = (values + ["", "", ""])[:3]
            # IPv6 can only bring a default route when it is configured.
            changes = [] if ipv4 == "yes" else ["ipv4.never-default", "yes"]
            if method in ("auto", "dhcp", "manual") and ipv6 != "yes":
                changes += ["ipv6.never-default", "yes"]
            if not changes:
                continue
            run("nmcli", "connection", "modify", connection, *changes)
            run("nmcli", "device", "reapply", name)
            print(f"~ {name}: data NIC set to never take the default route", flush=True)
            continue
        routes = json.loads(subprocess.run(["ip", "-j", "route", "show", "default", "dev", name],
                                           capture_output=True, text=True).stdout or "[]")
        if routes:
            raise SystemExit(f"ERROR: data NIC {name} holds a default route and is not managed by "
                             f"NetworkManager. Remove the route (sudo ip route del default dev {name}) "
                             "or list the NIC in omr.management_interfaces of node.json5")


def build_stale():
    """Why the colcon build in install/ no longer matches this checkout, or None.

    The Router runs from install/, so after `git pull` it would keep the old
    programs (and may reject a node.json5 that the new code writes)."""
    binary = ROOT / "install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd"
    if not binary.exists():
        return "it was never built"
    stamp = ROOT / "install/.built"   # written by build.sh when a build succeeds
    built = (stamp if stamp.exists() else binary).stat().st_mtime
    inputs = [*(ROOT / "ros2_ws/src").rglob("*"), *(ROOT / "patches").glob("zenoh*"),
              ROOT / "build.sh", BRINGUP / "build-zenoh-guard.sh"]
    if any(path.is_file() and path.stat().st_mtime > built for path in inputs):
        return "the C++ sources changed"
    source = ROOT / "control/multipath"
    for package in (ROOT / "install/rmw_multipath_cpp/local/lib").glob("python3*/dist-packages/multipath"):
        names = {p.name for p in source.glob("*.py")}
        installed = {p.name for p in package.glob("*.py")} - {"_source.py"}
        if names != installed or any((source / n).read_bytes() != (package / n).read_bytes() for n in names):
            return "the Python sources changed"
    return None


def ensure_build():
    """Rebuild install/ as the invoking user when it is older than the checkout."""
    reason = build_stale()
    if reason:
        print(f"~ the build in install/ is out of date ({reason}); rebuilding it (several minutes)", flush=True)
        if as_user(["bash", BRINGUP / "install.sh"], stdout=sys.stderr).returncode:
            raise SystemExit("the build failed; fix it and rerun (`./multipath setup` rebuilds too)")


def ensure(unit, script, profile, installed=None, restart_needed=False, extra=()):
    """Install a service from PROFILE unless it already runs with that profile
    and with the current programs of this repository.

    An installed profile that differs (node.json5 changed) is backed up and
    replaced; programs that changed (the repository was updated) are
    reinstalled.  Either way the service is restarted so that it applies."""
    stamp = INSTALLED_CODE / (unit.removesuffix(".service") + ".code")
    current = code_digest()
    # No record: installed by an earlier version, so its programs are unknown.
    updated = active(unit) and (not stamp.exists() or stamp.read_text().strip() != current)
    differs = False
    if installed and Path(installed).exists():
        differs = (normalized(json.loads(Path(installed).read_text()))
                   != normalized(json.loads(Path(profile).read_text())))
    def installed_now():
        INSTALLED_CODE.mkdir(parents=True, exist_ok=True, mode=0o755)
        write(stamp, current + "\n", 0o644)
        return True
    if differs or updated:
        if differs:
            backup = Path(str(installed) + ".replaced-" + time.strftime("%Y%m%d%H%M%S"))
            Path(installed).replace(backup)
            print(f"~ {unit}: node.json5 changed; replacing {installed} (previous copy: {backup})")
        else:
            print(f"~ {unit}: the repository was updated; reinstalling it")
        step(script, profile, *extra)
        run("systemctl", "restart", unit if unit.endswith(".service") else unit + ".service")
        return installed_now()
    if not active(unit) or restart_needed:
        step(script, profile, *extra)
        return installed_now()
    print(f"= {unit} already running with this profile")
    return False


def invoking_user():
    """The user who ran sudo (owner of the repository, ROS and SSH keys)."""
    uid = os.environ.get("SUDO_UID")
    entry = pwd.getpwuid(int(uid)) if uid else pwd.getpwuid(os.getuid())
    return entry


def as_user(argv, user=None, **kwargs):
    """Run ARGV as the invoking user (their SSH keys, their files)."""
    user = user or invoking_user()
    if os.getuid() != 0 or user.pw_uid == 0:
        return subprocess.run([str(a) for a in argv], **kwargs)
    env = {"HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name,
           "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "XDG_RUNTIME_DIR": f"/run/user/{user.pw_uid}"}
    for key in ("SSH_AUTH_SOCK", "TERM", "LANG"):
        if key in os.environ:
            env[key] = os.environ[key]
    return subprocess.run(["setpriv", f"--reuid={user.pw_uid}", f"--regid={user.pw_gid}",
                           "--init-groups", "--"] + [str(a) for a in argv], env=env, **kwargs)


def restart_user_router():
    """Restart the invoking user's Router so that it uses the new enrollment."""
    result = as_user(["systemctl", "--user", "restart", "rmw-multipath-router.service"],
                     capture_output=True, text=True)
    if result.returncode:
        print("note: restart the Router yourself: systemctl --user restart rmw-multipath-router")


def enroll(config):
    run("bash", BRINGUP / "enroll.sh", config)
    restart_user_router()


def application_ports(data):
    """Delegated application ports: every class port plus spares, as both PCs derive them."""
    ports = sorted({c["port"] for c in data["communication"]["classes"].values()})
    return sorted(set(ports) | set(range(min(ports), min(ports) + max(4, len(ports)))))


def fetch(url, target, sha256):
    """Download URL to TARGET once and verify its pinned SHA256."""
    import urllib.request
    target = Path(target)
    if target.exists() and file_sha256(target) == sha256:
        return target
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    pending = target.with_name(target.name + ".part")
    print(f"downloading {url}", flush=True)
    with urllib.request.urlopen(url, timeout=60) as response, open(pending, "wb") as stream:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            stream.write(chunk)
    if file_sha256(pending) != sha256:
        pending.unlink()
        raise SystemExit(f"checksum mismatch for {url}; nothing was installed")
    pending.chmod(0o644)
    pending.replace(target)
    return target


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def protect_tree(path):
    """Root-owned, no group/other access (what the installers require)."""
    for item in [Path(path), *Path(path).rglob("*")]:
        if item.is_symlink():
            continue
        os.chown(item, 0, 0)
        item.chmod(item.stat().st_mode & 0o700 | (0o700 if item.is_dir() else 0))


# Saving node.json5 applies this PC's part of it (rmw-multipath-apply.path).
# The watch runs root code from this repository, so it applies only while the
# programs are the ones the user last ran with sudo: after `git pull` (or any
# edit of bringup/ or control/) it waits for `sudo ./multipath omr` again.
APPLY_STATE = Path("/var/lib/rmw-multipath-apply")
APPLY_STATUS = APPLY_STATE / "status.json"
APPLY_UNIT = "rmw-multipath-apply"
_LOCK = None


# Services of each role that the other role must not leave running: a robot's
# OMR Router VM holds the data NICs that the control PC's OMR Server needs, and
# the reverse.  multipath-peer-network serves both, so it is only stopped here;
# the provisioning reinstalls it with the new role.
ROLE_UNITS = {
    "router": ["multipath-omr-links", "rmw-multipath-omr-router", "rmw-multipath-omr-router-network"],
    "server": ["multipath-ss-auto-server", "multipath-mqvpn-auto-server*", "multipath-server-l2",
               "systemd-nspawn@rmw-omr-server", "systemd-nspawn@rmw-multipath-omr-server",
               "rmw-multipath-omr-server-network"],
}
BACKEND = "multipath-backend-"


def units_in_use(patterns, enabled=True):
    """Units (service names without suffix, or full names) that run or start at boot."""
    patterns = [name if name.endswith((".path", ".service")) else name + ".service" for name in patterns]
    commands = [["systemctl", "list-units", "--plain", "--no-legend", "--state=active,activating"]]
    if enabled:
        commands.append(["systemctl", "list-unit-files", "--plain", "--no-legend", "--state=enabled"])
    names = set()
    for command in commands:
        listing = subprocess.run([*command, *patterns], capture_output=True, text=True).stdout
        names |= {line.split()[0] for line in listing.splitlines() if line.split()}
    return sorted(names)


def leftover_units(role, node, peers):
    """(services of the other role, backends of pairings node.json5 no longer has)."""
    wanted = {f"{BACKEND}{node}-{peer}.service" for peer in peers}
    other = units_in_use(ROLE_UNITS["router" if role == "server" else "server"])
    return other, [unit for unit in units_in_use([BACKEND + "*"]) if unit not in wanted]


def stop_everything():
    """`multipath down`: stop this PC's root services and keep them off at boot.

    Profiles, certificates and the OMR images stay, so that `multipath omr`
    starts the same setup again."""
    exclusive()
    watch = [f"{APPLY_UNIT}.path"]   # first: it must not start an apply meanwhile
    services = ["multipath-peer-network", "rmw-multipath-omr", BACKEND + "*",
                *ROLE_UNITS["router"], *ROLE_UNITS["server"], "multipath-addresses"]
    for patterns in (watch, services):
        units = units_in_use(patterns)
        if units:
            run("systemctl", "disable", "--now", *units)
    # Started by multipath-server-l2 with systemd-run: no unit file to disable.
    helpers = units_in_use(["multipath-server-autoip-*"], enabled=False)
    if helpers:
        run("systemctl", "stop", *helpers)
    running = units_in_use(watch + services + ["multipath-server-autoip-*"])
    if running:
        raise SystemExit("ERROR: still running or enabled: " + " ".join(running))


def retire_leftovers(data, assume_yes=False):
    """Stop what an earlier role or pairing of this PC left running, after asking."""
    role, node = data["node"]["role"], data["node"]["id"]
    other, backends = leftover_units(role, node, [peer["id"] for peer in data["peers"]])
    if not other and not backends:
        return
    names = {"server": "control PC", "router": "robot"}
    before = names["router" if role == "server" else "server"]
    print(f"This PC still runs services of an earlier setup{f' as a {before}' if other else ''}:")
    for unit in other + backends:
        print(f"  {unit}")
    if not assume_yes:
        if os.environ.get("RMW_MULTIPATH_AUTO_APPLY") or not sys.stdin.isatty():
            if other:
                raise SystemExit(f"they conflict with its role now ({names[role]}); run the command in a "
                                 "terminal, or with --yes, to stop them")
            print("note: left running; rerun the command in a terminal to stop them")
            return
        answer = input(f"Stop and disable them, and continue as a {names[role]}? [Y/n] ").strip().lower()
        if answer not in {"", "y", "yes"}:
            raise SystemExit("nothing was changed")
    if other:
        subprocess.run(["systemctl", "stop", "multipath-peer-network.service"], check=False)
    run("systemctl", "disable", "--now", *other, *backends)


def exclusive():
    """One provisioning run at a time (a manual run and the json5 watch)."""
    global _LOCK
    import fcntl
    if _LOCK is None:
        _LOCK = open("/run/rmw-multipath-apply.lock", "w")
        try:
            fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("~ waiting for another `multipath omr` run (or the node.json5 watch) to finish", flush=True)
            fcntl.flock(_LOCK, fcntl.LOCK_EX)


def file_sha256_or_none(path):
    try:
        return file_sha256(path)
    except OSError:
        return None


def read_apply_status(path=None):
    try:
        return json.loads(Path(path or APPLY_STATUS).read_text())
    except (OSError, ValueError):
        return None


def record_apply(config, state, message="", notes=(), path=None):
    """Write the outcome of applying CONFIG (shown by `./multipath status`)."""
    write(path or APPLY_STATUS, {
        "state": state, "config": str(config), "config_sha256": file_sha256_or_none(config),
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "message": message, "notes": list(notes)},
        mode=0o644)
    Path(path or APPLY_STATUS).parent.chmod(0o755)


def watch_units(config, user, role, python="/usr/bin/python3"):
    """The path and service units that apply CONFIG whenever it is saved."""
    environment = " ".join(f'"{k}={v}"' for k, v in (
        ("SUDO_UID", user.pw_uid), ("SUDO_GID", user.pw_gid), ("SUDO_USER", user.pw_name),
        ("RMW_MULTIPATH_CONFIG_FILE", config)))
    path_unit = (
        "[Unit]\nDescription=Apply rmw_multipath node.json5 when it is saved\n\n"
        f"[Path]\nPathChanged={config}\nUnit={APPLY_UNIT}.service\n\n"
        "[Install]\nWantedBy=multi-user.target\n")
    service = (
        "[Unit]\nDescription=Apply this PC's part of rmw_multipath node.json5\n"
        "After=network-online.target\n\n"
        f"[Service]\nType=oneshot\nEnvironment={environment}\n"
        f"ExecStart={python} {BRINGUP / 'apply-config.py'} --role {role}\n"
        "TimeoutStartSec=1h\n")
    return path_unit, service


def install_config_watch(config, role):
    """Install (or refresh) the watch; remember the code it may run."""
    config = Path(config).resolve()
    path_unit, service = watch_units(config, invoking_user(), role)
    changed = write(f"/etc/systemd/system/{APPLY_UNIT}.path", path_unit, mode=0o644)
    changed |= write(f"/etc/systemd/system/{APPLY_UNIT}.service", service, mode=0o644)
    write(APPLY_STATE / "code.sha256", code_digest() + "\n", mode=0o644)
    if changed:
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", f"{APPLY_UNIT}.path"], check=True, capture_output=True)
    subprocess.run(["systemctl", "restart" if changed else "start", f"{APPLY_UNIT}.path"], check=True)
