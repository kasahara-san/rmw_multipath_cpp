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
