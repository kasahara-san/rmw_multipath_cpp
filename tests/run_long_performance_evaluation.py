#!/usr/bin/env python3
"""Unattended, resumable physical performance matrix with guaranteed cleanup."""
import argparse
import json
import os
from pathlib import Path
import pwd
import random
import re
import shlex
import signal
import statistics
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evidence/long-performance-evaluation-20261207"
CONFIGS = OUT / "configs"
CORPUS = OUT / "corpus/mst110cr-livox.cdrpack"
# Path of this repository on the robot PC (default: the same path as here).
REMOTE_ROOT = os.environ.get("RMW_MULTIPATH_REMOTE_ROOT", str(Path(__file__).resolve().parents[1]))
REMOTE_OUT = REMOTE_ROOT + "/evidence/long-performance-evaluation-20261207"
REMOTE_CORPUS = REMOTE_OUT + "/corpus/mst110cr-livox.cdrpack"
PEER = "192.168.50.10"
PEER_FALLBACKS = ("192.168.50.10", "192.168.51.10", "192.168.62.10")
COMMON_KEY = ROOT / "state/secrets/letnote_ed25519"
ROOT_KEY = Path("/run/rmw-long-evaluation/remote-root-key")
KNOWN_HOSTS = Path("/home/common/.ssh/known_hosts")
NETEM = ROOT / "bringup/network-impair.py"
NETEM_CONFIG = ROOT / "tests/fixtures/performance-evaluation-paths.json"
LOCAL_NETEM_STATE = Path("/run/rmw-long-evaluation-control-netem/state.json")
PATH_ADDRESSES = {
    "wifi1": ("192.168.50.20", "192.168.50.10"),
    "wifi2": ("192.168.51.20", "192.168.51.10"),
    "rajant": ("192.168.62.20", "192.168.62.10"),
}
SEED = 20261207


def base_ssh(user, key, peer=PEER):
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-i", str(key), f"{user}@{peer}"]


SSH_COMMON = base_ssh("common", COMMON_KEY)


def base_scp(peer):
    return ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
            "-i", str(COMMON_KEY)]


class Evaluation:
    def __init__(self, args):
        if os.geteuid() != 0: raise PermissionError("runner must execute as root system service")
        self.args = args; self.stop = False; self.current_variant = None; self.children = []
        self.started = time.time(); self.deadline = self.started + args.max_hours * 3600
        self.user = pwd.getpwnam("common")
        OUT.mkdir(parents=True, exist_ok=True); (OUT / "raw").mkdir(exist_ok=True)
        self.progress_file = OUT / "progress.jsonl"
        signal.signal(signal.SIGTERM, self.request_stop); signal.signal(signal.SIGINT, self.request_stop)

    def request_stop(self, signum, _frame):
        self.stop = True; self.log("stop_requested", signal=signum)

    def log(self, event, **fields):
        row = {"time": time.time(), "event": event, **fields}
        with self.progress_file.open("a") as stream: stream.write(json.dumps(row, sort_keys=True) + "\n")
        print(json.dumps(row, sort_keys=True), flush=True)

    def common_env(self):
        return {"HOME": "/home/common", "USER": "common", "LOGNAME": "common",
                "XDG_RUNTIME_DIR": "/run/user/1000",
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin")}

    def common_prefix(self):
        env = self.common_env(); flat = ["runuser", "-u", "common", "--", "env"]
        return flat + [f"{key}={value}" for key, value in env.items()]

    def run(self, argv, **kwargs):
        return subprocess.run(argv, check=True, text=True, **kwargs)

    def run_common(self, argv, **kwargs): return self.run(self.common_prefix() + list(argv), **kwargs)
    def popen_common(self, argv, **kwargs): return subprocess.Popen(self.common_prefix() + list(argv), **kwargs)

    def remote_common(self, script, preferred=None, **kwargs):
        peers = ([preferred] if preferred else []) + [peer for peer in PEER_FALLBACKS if peer != preferred]
        last = None
        for peer in peers:
            try:
                return self.run(base_ssh("common", COMMON_KEY, peer) +
                                ["bash -lc " + shlex.quote(script)], **kwargs)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                last = error
        raise last

    def scp_to(self, source, destination, recursive=False, preferred=None):
        peers = ([preferred] if preferred else []) + [peer for peer in PEER_FALLBACKS if peer != preferred]
        last = None
        for peer in peers:
            command = base_scp(peer)
            if recursive: command.append("-r")
            try: return self.run(command + [str(source), f"common@{peer}:{destination}"])
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error: last = error
        raise last

    def scp_from(self, source, destination, preferred=None):
        peers = ([preferred] if preferred else []) + [peer for peer in PEER_FALLBACKS if peer != preferred]
        last = None
        for peer in peers:
            try: return self.run(base_scp(peer) + [f"common@{peer}:{source}", str(destination)], timeout=20)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error: last = error
        raise last

    def remote_root(self, args, **kwargs):
        command = shlex.join([str(value) for value in args])
        last = None
        for peer in PEER_FALLBACKS:
            try: return self.run(base_ssh("root", ROOT_KEY, peer) + [command], **kwargs)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error: last = error
        raise last

    def local_impair(self, args, **kwargs):
        command = ["python3", str(NETEM), "--config", str(NETEM_CONFIG),
                   "--state", str(LOCAL_NETEM_STATE)] + list(args)
        return self.run(command, **kwargs)

    def restore_impairment(self):
        errors = []
        for name, call in (("control", lambda: self.local_impair(["restore"], capture_output=True)),
                           ("robot", lambda: self.remote_root(["restore"], capture_output=True))):
            try: call()
            except Exception as error: errors.append(f"{name}: {error}")
        if errors: raise RuntimeError("; ".join(errors))

    def apply_rate(self, rate):
        args = ["apply"]
        for name in PATH_ADDRESSES: args += ["--path", name]
        args += ["--rate-mbit", str(rate)]
        # The dominant ROS direction is robot -> control.  Both control USB
        # radios expose an unreplaceable noqueue root, while every robot data
        # NIC has a restorable fq_codel root.  Shape only robot egress rather
        # than bypassing network-impair.py's restoration safety check.
        last = None
        for attempt in range(1, 13):
            try:
                self.interface_map(True, timeout=15)
                self.remote_root(args, capture_output=True, timeout=30)
                return
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as error:
                last = error
                self.log("rate_apply_retry", rate_mbit=rate, attempt=attempt, error=str(error))
                try: self.remote_root(["restore"], capture_output=True, timeout=30)
                except Exception: pass
                time.sleep(5)
        raise last

    def sync_remote(self):
        self.remote_common(f"mkdir -p {REMOTE_OUT}/corpus {REMOTE_ROOT}/tests; python3 - <<'PY'\n"
                           f"from pathlib import Path\nimport shutil\np=Path('{REMOTE_OUT}/configs')\n"
                           "shutil.rmtree(p) if p.exists() else None\nPY")
        for source, destination in (
            (ROOT / "tests/long_performance_peer.py", f"{REMOTE_ROOT}/tests/long_performance_peer.py"),
            (ROOT / "tests/network_capacity_probe.py", f"{REMOTE_ROOT}/tests/network_capacity_probe.py"),
        ): self.scp_to(source, destination)
        expected = json.loads(CORPUS.with_suffix(CORPUS.suffix + ".json").read_text())["corpus_sha256"]
        check = self.remote_common(
            f"sha256sum {REMOTE_CORPUS} 2>/dev/null | cut -d' ' -f1",
            capture_output=True)
        if check.stdout.strip() != expected:
            self.scp_to(CORPUS, REMOTE_CORPUS)
        self.scp_to(CORPUS.with_suffix(CORPUS.suffix + ".json"), REMOTE_CORPUS + ".json")
        self.scp_to(CONFIGS, REMOTE_OUT + "/", recursive=True)
        self.log("remote_sync_complete")

    def interface_map(self, remote=False, timeout=75):
        deadline = time.monotonic() + timeout; last = None
        while True:
            try:
                if remote:
                    raw = self.remote_root(["list"], capture_output=True, timeout=20).stdout
                else:
                    raw = self.local_impair(["list"], capture_output=True).stdout
                rows = json.loads(raw)["paths"]; aliases = json.loads(NETEM_CONFIG.read_text())["paths"]; result = {}
                for name, addresses in PATH_ADDRESSES.items():
                    address = addresses[1] if remote else addresses[0]
                    physical = set(aliases[name].get("physical_ids", []))
                    match = [row for row in rows if row["address"] == address or row["physical_id"] in physical]
                    unique = {row["physical_id"]: row for row in match}
                    if len(unique) != 1: raise RuntimeError(f"{name} resolved to {len(unique)} paths")
                    result[name] = next(iter(unique.values()))["interface"]
                return result
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError, ValueError, KeyError) as error:
                last = error
                if time.monotonic() >= deadline: raise last
                time.sleep(2)

    def counters(self, remote=False):
        mapping = self.interface_map(remote); result = {}
        for name, interface in mapping.items():
            script = f"cat /sys/class/net/{interface}/statistics/rx_bytes /sys/class/net/{interface}/statistics/tx_bytes"
            raw = (self.remote_common(script, capture_output=True).stdout if remote else
                   self.run(["bash", "-lc", script], capture_output=True).stdout)
            rx, tx = map(int, raw.split()); result[name] = {"interface": interface, "rx_bytes": rx, "tx_bytes": tx}
        return result

    @staticmethod
    def delta(before, after):
        return {name: {"interface": after[name]["interface"],
                       "rx_bytes": after[name]["rx_bytes"] - before[name]["rx_bytes"],
                       "tx_bytes": after[name]["tx_bytes"] - before[name]["tx_bytes"]}
                for name in before}

    def clock_snapshot(self):
        command = "timedatectl show -p NTPSynchronized; chronyc tracking"
        local = self.run(["bash", "-lc", command], capture_output=True).stdout
        remote = self.remote_common(command, capture_output=True).stdout
        def parse(value):
            synchronized = "NTPSynchronized=yes" in value
            match = re.search(r"RMS offset\s*:\s*([+-]?[0-9.]+) seconds", value)
            rms = abs(float(match.group(1))) if match else None
            return {"synchronized": synchronized, "rms_offset_seconds": rms, "raw": value}
        result = {"control": parse(local), "robot": parse(remote)}
        result["latency_valid"] = all(x["synchronized"] and x["rms_offset_seconds"] is not None and
                                      x["rms_offset_seconds"] <= .002 for x in result.values())
        return result

    def path_ping(self, name, interface, peer):
        command = ["ping", "-I", interface, "-c", "50", "-i", ".1", "-W", "1", peer]
        run = subprocess.run(command, text=True, capture_output=True)
        times = []
        for line in run.stdout.splitlines():
            if "time=" in line:
                try: times.append(float(line.split("time=", 1)[1].split()[0]))
                except ValueError: pass
        return {"path": name, "sent": 50, "received": len(times), "loss_percent": (50-len(times))*2,
                "rtt_ms": {"mean": statistics.fmean(times) if times else None,
                           "stdev": statistics.stdev(times) if len(times)>1 else 0 if times else None,
                           "min": min(times) if times else None, "max": max(times) if times else None},
                "raw": run.stdout + run.stderr}

    def capacity_trial(self, name, repeat, seconds=10):
        control, robot = PATH_ADDRESSES[name]; port = 29880 + repeat
        server_tmp = Path(f"/tmp/rmw-capacity-{name}-{repeat}-server.json")
        client_tmp = f"/tmp/rmw-capacity-{name}-{repeat}-client.json"
        server_log = (OUT / "preflight" / f"capacity-{name}-{repeat}-server.log").open("w")
        server = self.popen_common(["python3", str(ROOT / "tests/network_capacity_probe.py"), "server",
            "--bind", control, "--port", str(port), "--seconds", str(seconds), "--output", str(server_tmp)],
            stdout=server_log, stderr=subprocess.STDOUT)
        time.sleep(.5)
        remote_command = f"python3 {REMOTE_ROOT}/tests/network_capacity_probe.py client --bind {robot} --connect {control} --port {port} --seconds {seconds} --output {client_tmp}"
        client = self.remote_common(remote_command, capture_output=True, timeout=seconds + 20)
        server.wait(timeout=seconds + 20); server_log.close()
        destination = OUT / "preflight" / f"capacity-{name}-{repeat}-client.json"
        self.scp_from(client_tmp, destination, preferred=robot)
        local_destination = OUT / "preflight" / f"capacity-{name}-{repeat}-server.json"
        server_tmp.replace(local_destination)
        return {"path": name, "repeat": repeat, "client": json.loads(destination.read_text()),
                "server": json.loads(local_destination.read_text()), "remote_stdout": client.stdout}

    def preflight(self, short=False):
        directory = OUT / "preflight"; directory.mkdir(exist_ok=True)
        snapshot = directory / "report.json"
        if snapshot.exists() and not short:
            previous = json.loads(snapshot.read_text())
            if not previous.get("short") and all(sum(x["path"] == name for x in previous.get("capacities", [])) >= 3 for name in PATH_ADDRESSES):
                self.log("preflight_reused"); return previous
        self.restore_impairment(); local = self.interface_map(False); remote = self.interface_map(True)
        clock = self.clock_snapshot(); pings = [self.path_ping(name, local[name], PATH_ADDRESSES[name][1]) for name in PATH_ADDRESSES]
        capacities = []
        for name in PATH_ADDRESSES:
            for repeat in range(1 if short else 3): capacities.append(self.capacity_trial(name, repeat, 3 if short else 10))
        report = {"schema_version": 1, "status": "PASS", "short": short, "clock": clock,
                  "interfaces": {"control": local, "robot": remote}, "pings": pings, "capacities": capacities,
                  "qdisc": {"control": json.loads(self.local_impair(["status"], capture_output=True).stdout),
                              "robot": json.loads(self.remote_root(["status"], capture_output=True).stdout)}}
        snapshot.write_text(json.dumps(report, indent=2) + "\n"); self.log("preflight_complete", latency_valid=clock["latency_valid"])
        return report

    def plan(self):
        path = OUT / "plan.json"
        if path.exists(): return json.loads(path.read_text())["trials"]
        trials = []
        for transport in ("direct", "mptcp", "mpquic"):
            paths = PATH_ADDRESSES if transport == "direct" else [None]
            for direct_path in paths:
                for load in (8, 15, 25, 35):
                    for repeat in range(1, 6):
                        label = f"exp1-{transport}{'-'+direct_path if direct_path else ''}-load{load}-r{repeat}"
                        trials.append({"id": label, "experiment": 1, "transport": transport,
                                       "direct_path": direct_path, "load_mbps": load, "rate_mbit": 10, "repeat": repeat})
        for transport in ("mptcp", "mpquic"):
            for priority in (False, True):
                for rate in (10, 6, 4, 2.5, 1.5):
                    for repeat in range(1, 6):
                        state = "on" if priority else "off"
                        trials.append({"id": f"exp2-{transport}-{state}-rate{rate}-r{repeat}", "experiment": 2,
                            "transport": transport, "priority": priority, "rate_mbit": rate, "repeat": repeat})
        for priority in (False, True):
            for rate in (10, 6, 4, 2.5, 1.5):
                for repeat in range(1, 4):
                    state = "on" if priority else "off"
                    trials.append({"id": f"exp2-mixed-{state}-rate{rate}-r{repeat}", "experiment": 2,
                        "transport": "mixed", "priority": priority, "rate_mbit": rate, "repeat": repeat})
        random.Random(SEED).shuffle(trials)
        path.write_text(json.dumps({"schema_version": 1, "seed": SEED, "trial_count": len(trials), "trials": trials}, indent=2) + "\n")
        return trials

    def user_systemctl(self, *args): self.run_common(["systemctl", "--user", *args])

    def switch_variant(self, variant):
        if variant == self.current_variant: return
        self.restore_impairment(); local = CONFIGS / f"{variant}-control.json5"
        remote = f"{REMOTE_OUT}/configs/{variant}-robot.json5"
        drop = Path("/home/common/.config/systemd/user/rmw-multipath-router.service.d/90-long-evaluation.conf")
        drop.parent.mkdir(parents=True, exist_ok=True); drop.write_text(f"[Service]\nEnvironment=\"RMW_MULTIPATH_CONFIG_FILE={local}\"\n")
        os.chown(drop, self.user.pw_uid, self.user.pw_gid)
        remote_drop = "/home/common/.config/systemd/user/rmw-multipath-router.service.d/90-long-evaluation.conf"
        content = f"[Service]\nEnvironment=\"RMW_MULTIPATH_CONFIG_FILE={remote}\"\n"
        self.remote_common(f"mkdir -p $(dirname {remote_drop}); printf %s {shlex.quote(content)} > {remote_drop}; systemctl --user daemon-reload; systemctl --user restart rmw-multipath-router.service")
        self.user_systemctl("daemon-reload"); self.user_systemctl("restart", "rmw-multipath-router.service")
        time.sleep(8); self.user_systemctl("is-active", "--quiet", "rmw-multipath-router.service")
        self.remote_common("systemctl --user is-active --quiet rmw-multipath-router.service")
        self.interface_map(False); self.interface_map(True)
        self.current_variant = variant; self.log("variant_switched", variant=variant)

    def restore_router(self):
        drop = Path("/home/common/.config/systemd/user/rmw-multipath-router.service.d/90-long-evaluation.conf")
        drop.unlink(missing_ok=True)
        self.remote_common("python3 - <<'PY'\nfrom pathlib import Path\nPath('/home/common/.config/systemd/user/rmw-multipath-router.service.d/90-long-evaluation.conf').unlink(missing_ok=True)\nPY\nsystemctl --user daemon-reload; systemctl --user restart rmw-multipath-router.service")
        self.user_systemctl("daemon-reload"); self.user_systemctl("restart", "rmw-multipath-router.service"); time.sleep(8)
        self.current_variant = None

    def direct_processes(self, path, directory):
        cfg = CONFIGS / "direct" / path; remote_cfg = f"{REMOTE_OUT}/configs/direct/{path}"
        self.cleanup_local_direct()
        robot_peer = PATH_ADDRESSES[path][1]
        self.cleanup_remote_direct(preferred=robot_peer)
        binary = ROOT / "install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core"
        local_cmd = (f"source /opt/ros/humble/setup.bash; source {ROOT}/install/setup.bash; "
            f"export RMW_MULTIPATH_POLICY_FILE={cfg}/control-native.json ZENOH_ROUTER_CONFIG_URI={cfg}/control-router.json RMW_MULTIPATH_CLASS_LINKS=0; "
            f"echo $$ > /tmp/rmw-long-direct-control-router.pid; exec {binary}")
        remote_cmd = (f"source /opt/ros/humble/setup.bash; source {REMOTE_ROOT}/install/setup.bash; "
            f"export RMW_MULTIPATH_POLICY_FILE={remote_cfg}/robot-native.json ZENOH_ROUTER_CONFIG_URI={remote_cfg}/robot-router.json RMW_MULTIPATH_CLASS_LINKS=0; "
            f"echo $$ > /tmp/rmw-long-direct-router.pid; "
            f"exec {REMOTE_ROOT}/install/rmw_multipath_cpp/lib/rmw_multipath_cpp/rmw_zenohd_core")
        local_log = (directory / "direct-control-router.log").open("w"); remote_log = (directory / "direct-robot-router.log").open("w")
        local = self.popen_common(["bash", "-lc", local_cmd], stdout=local_log, stderr=subprocess.STDOUT)
        remote = subprocess.Popen(base_ssh("common", COMMON_KEY, robot_peer) +
                                  ["bash -lc " + shlex.quote(remote_cmd)],
                                  stdout=remote_log, stderr=subprocess.STDOUT, text=True)
        time.sleep(4)
        if local.poll() is not None or remote.poll() is not None:
            try: self.cleanup_local_direct()
            except Exception: pass
            try: self.cleanup_remote_direct(preferred=robot_peer)
            except Exception: pass
            self.stop_processes([(local, local_log), (remote, remote_log)])
            raise RuntimeError("direct Router failed to start")
        return [(local, local_log), (remote, remote_log)], robot_peer

    @staticmethod
    def cleanup_local_direct():
        pidfile = Path("/tmp/rmw-long-direct-control-router.pid")
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text().strip())
                command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
                if b"rmw_zenohd_core" in command:
                    os.kill(pid, signal.SIGINT)
                    for _ in range(50):
                        if not Path(f"/proc/{pid}").exists(): break
                        time.sleep(.1)
                    else: os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError): pass
        for name in ("/tmp/rmw-long-direct-control-router.pid",
                     "/tmp/rmw-long-control.sock", "/tmp/rmw-long-control.sock.lock"):
            Path(name).unlink(missing_ok=True)

    def cleanup_remote_direct(self, preferred=None):
        script = """python3 - <<'PY'
import os, signal, time
from pathlib import Path
pidfile = Path('/tmp/rmw-long-direct-router.pid')
if pidfile.exists():
    try:
        pid = int(pidfile.read_text().strip())
        command = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\\0', b' ')
        if b'rmw_zenohd_core' in command:
            os.kill(pid, signal.SIGINT)
            for _ in range(50):
                if not Path(f'/proc/{pid}').exists(): break
                time.sleep(.1)
            else: os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError): pass
for name in ('/tmp/rmw-long-direct-router.pid', '/tmp/rmw-long-robot.sock', '/tmp/rmw-long-robot.sock.lock'):
    Path(name).unlink(missing_ok=True)
PY"""
        self.remote_common(script, preferred=preferred, capture_output=True, timeout=20)

    @staticmethod
    def stop_processes(processes):
        for process, _ in processes:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill(); process.wait()
        for _, stream in processes: stream.close()

    @staticmethod
    def cleanup_local_peer(pidfile):
        pidfile = Path(pidfile)
        if pidfile.exists():
            try:
                pid = int(pidfile.read_text().strip())
                command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
                if b"long_performance_peer.py" in command:
                    os.kill(pid, signal.SIGTERM)
                    for _ in range(20):
                        proc = Path(f"/proc/{pid}")
                        if not proc.exists() or "Z" in proc.joinpath("stat").read_text().split()[2]: break
                        time.sleep(.1)
                    else: os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError, IndexError): pass
        pidfile.unlink(missing_ok=True)

    def cleanup_remote_peer(self, pidfile, preferred=None):
        script = f"""python3 - <<'PY'
import os, signal, time
from pathlib import Path
pidfile = Path({pidfile!r})
if pidfile.exists():
    try:
        pid = int(pidfile.read_text().strip())
        command = Path(f'/proc/{{pid}}/cmdline').read_bytes().replace(b'\\0', b' ')
        if b'long_performance_peer.py' in command:
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                proc = Path(f'/proc/{{pid}}')
                if not proc.exists() or proc.joinpath('stat').read_text().split()[2] == 'Z': break
                time.sleep(.1)
            else: os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError, IndexError): pass
pidfile.unlink(missing_ok=True)
PY"""
        self.remote_common(script, preferred=preferred, capture_output=True, timeout=20)

    @staticmethod
    def wait_json(path, timeout):
        deadline = time.monotonic() + timeout; path = Path(path); last = None
        while time.monotonic() < deadline:
            try:
                data = json.loads(path.read_text())
                if data.get("measurement_complete"): return data
            except (OSError, json.JSONDecodeError) as error: last = error
            time.sleep(.25)
        raise TimeoutError(f"measurement JSON not ready: {path}: {last}")

    def node_envs(self, trial):
        if trial["transport"] == "direct":
            path = trial["direct_path"]; local_cfg = CONFIGS / "direct" / path; remote_cfg = f"{REMOTE_OUT}/configs/direct/{path}"
            local = (f"source /opt/ros/humble/setup.bash; source {ROOT}/install/setup.bash; export RMW_IMPLEMENTATION=rmw_multipath_cpp ROS_DOMAIN_ID=252 "
                     f"RMW_MULTIPATH_POLICY_FILE={local_cfg}/control-native.json ZENOH_SESSION_CONFIG_URI={local_cfg}/control-session.json; ")
            remote = (f"source /opt/ros/humble/setup.bash; source {REMOTE_ROOT}/install/setup.bash; export RMW_IMPLEMENTATION=rmw_multipath_cpp ROS_DOMAIN_ID=253 "
                      f"RMW_MULTIPATH_POLICY_FILE={remote_cfg}/robot-native.json ZENOH_SESSION_CONFIG_URI={remote_cfg}/robot-session.json; ")
        else:
            local = f"source /opt/ros/humble/setup.bash; source {ROOT}/install/setup.bash; source /run/user/1000/rmw_multipath/current/env.bash; "
            remote = f"source /opt/ros/humble/setup.bash; source {REMOTE_ROOT}/install/setup.bash; source /run/user/1000/rmw_multipath/current/env.bash; "
        return local, remote

    def representative_capture(self, trial, directory):
        if not (trial["experiment"] == 1 and trial["transport"] in ("mptcp", "mpquic") and
                trial["load_mbps"] == 25 and trial["repeat"] == 1): return []
        processes = []; mapping = self.interface_map(False); capture_dir = directory / "pcap"; capture_dir.mkdir()
        for name, interface in mapping.items():
            stream = (directory / f"tcpdump-{name}.log").open("w")
            process = subprocess.Popen(["tcpdump", "-i", interface, "-s", "128", "-U", "-w", str(capture_dir / f"{name}.pcap"), "not", "port", "22"],
                                       stdout=stream, stderr=subprocess.STDOUT)
            processes.append((process, stream))
        return processes

    def trial_variant(self, trial):
        if trial["transport"] == "direct": return None
        if trial["experiment"] == 1: return "exp1-" + trial["transport"]
        return f"exp2-{trial['transport']}-{'on' if trial['priority'] else 'off'}"

    def run_trial(self, trial, warmup, measure, cooldown, smoke=False):
        directory = OUT / ("smoke" if smoke else "raw") / trial["id"]
        directory.mkdir(parents=True, exist_ok=True); os.chown(directory, self.user.pw_uid, self.user.pw_gid)
        done = directory / "DONE"
        if done.exists() and not smoke:
            self.log("trial_reused", trial=trial["id"]); return json.loads((directory / "report.json").read_text())
        variant = self.trial_variant(trial)
        if variant: self.switch_variant(variant)
        direct = []; direct_peer = None; captures = []; before_local = before_remote = None
        local_peer_pidfile = directory / "client.pid"; remote_peer_pidfile = None; server_peer = None
        started = time.time(); report = {"status": "FAIL", "trial": trial}
        try:
            self.restore_impairment(); self.apply_rate(trial["rate_mbit"]); time.sleep(2)
            before_local = self.counters(False); before_remote = self.counters(True)
            if trial["transport"] == "direct": direct, direct_peer = self.direct_processes(trial["direct_path"], directory)
            captures = self.representative_capture(trial, directory)
            local_env, remote_env = self.node_envs(trial); start_epoch_ns = time.time_ns() + 8_000_000_000
            experiment = "bag" if trial["experiment"] == 1 else "priority"
            common = (f"--experiment {experiment} --start-epoch-ns {start_epoch_ns} --warmup {warmup} --measure {measure} --cooldown {cooldown} "
                      f"--rpc-period 2 --rpc-timeout 5 --latency-valid")
            if experiment == "bag": common += f" --target-mbps {trial['load_mbps']} --corpus {REMOTE_CORPUS}"
            else: common += f" --class-hz 5 --class-payload-bytes {12500 if smoke else 125000}"
            remote_json = f"/tmp/rmw-long-{trial['id']}-server.json"
            remote_peer_pidfile = f"/tmp/rmw-long-{trial['id']}-server.pid"
            (directory / "client.json").unlink(missing_ok=True); local_peer_pidfile.unlink(missing_ok=True)
            self.remote_common(
                f"python3 -c \"from pathlib import Path; Path('{remote_json}').unlink(missing_ok=True); Path('{remote_peer_pidfile}').unlink(missing_ok=True)\"")
            server_cmd = remote_env + (f"echo $$ > {remote_peer_pidfile}; exec python3 {REMOTE_ROOT}/tests/long_performance_peer.py "
                                       f"server {common} --output {remote_json}")
            server_log = (directory / "server.log").open("w")
            server_peer = (PATH_ADDRESSES[trial["direct_path"]][1]
                           if trial["transport"] == "direct" else PEER)
            server = subprocess.Popen(base_ssh("common", COMMON_KEY, server_peer) +
                                      ["bash -lc " + shlex.quote(server_cmd)],
                                      stdout=server_log, stderr=subprocess.STDOUT, text=True)
            self.children.append(server)
            local_common = common.replace(f" --corpus {REMOTE_CORPUS}", f" --corpus {CORPUS}")
            client_cmd = local_env + (f"echo $$ > {local_peer_pidfile}; exec python3 {ROOT}/tests/long_performance_peer.py "
                                      f"client {local_common} --output {directory}/client.json")
            client_log = (directory / "client.log").open("w")
            client = self.popen_common(["bash", "-lc", client_cmd], stdout=client_log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            self.children.append(client); timeout = 8 + warmup + measure + cooldown + 35
            client_data = self.wait_json(directory / "client.json", timeout)
            server_destination = directory / "server.json"; server_destination.unlink(missing_ok=True)
            deadline = time.monotonic() + 35; last_scp = None
            while time.monotonic() < deadline:
                try:
                    self.scp_from(remote_json, server_destination, preferred=server_peer)
                    server_data = self.wait_json(server_destination, 1); break
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, TimeoutError) as error:
                    last_scp = error; server_destination.unlink(missing_ok=True); time.sleep(1)
            else: raise TimeoutError(f"remote measurement JSON not ready: {last_scp}")
            self.cleanup_local_peer(local_peer_pidfile)
            self.cleanup_remote_peer(remote_peer_pidfile, preferred=server_peer)
            for process in (client, server):
                try: process.wait(timeout=5)
                except subprocess.TimeoutExpired: process.kill(); process.wait()
                if process in self.children: self.children.remove(process)
            client_log.close(); server_log.close()
            after_local = self.counters(False); after_remote = self.counters(True)
            topics = {}
            for name, offered in server_data["offered"].items():
                received = client_data["topics"].get(name, {})
                topics[name] = {**received, "offered_messages": offered["messages"], "offered_bytes": offered["bytes"],
                    "delivery_rate": received.get("unique_sequences", 0) / offered["messages"] if offered["messages"] else 0}
            report = {"schema_version": 1, "status": "PASS" if client_data.get("status") == "PASS" and server_data.get("status") == "PASS" else "FAIL",
                "trial": trial, "started_at": started, "finished_at": time.time(), "start_epoch_ns": start_epoch_ns,
                "phases": {"warmup_seconds": warmup, "measure_seconds": measure, "cooldown_seconds": cooldown},
                "impairment_direction": "robot_to_control_egress", "clock_latency_valid": True,
                "client": client_data, "server": server_data, "topics": topics,
                "nic_bytes": {"control": self.delta(before_local, after_local), "robot": self.delta(before_remote, after_remote)}}
            if smoke:
                received = [value.get("unique_sequences", 0) for value in topics.values()]
                rpc = client_data.get("rpc", {})
                rpc_ok = all(rpc.get(name, {}).get("successes", 0) > 0 for name in ("service", "action", "cancel"))
                valid = bool(received) and all(value > 0 for value in received) and rpc_ok
                if not valid:
                    report["status"] = "FAIL"
                    report["smoke_validation_error"] = {"received_sequences": received, "rpc_ok": rpc_ok}
            (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n")
            if report["status"] == "PASS": done.write_text("PASS\n")
            else: done.unlink(missing_ok=True)
            self.log("trial_complete", trial=trial["id"], status=report["status"])
            return report
        except Exception as error:
            report["error"] = type(error).__name__ + ": " + str(error); report["finished_at"] = time.time()
            (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n")
            self.log("trial_error", trial=trial["id"], error=report["error"]); return report
        finally:
            self.stop_processes(captures)
            if local_peer_pidfile:
                try: self.cleanup_local_peer(local_peer_pidfile)
                except Exception as error: self.log("peer_local_cleanup_error", error=str(error))
            if remote_peer_pidfile:
                try: self.cleanup_remote_peer(remote_peer_pidfile, preferred=server_peer)
                except Exception as error: self.log("peer_remote_cleanup_error", error=str(error))
            if trial["transport"] == "direct":
                try: self.cleanup_local_direct()
                except Exception as error: self.log("direct_local_cleanup_error", error=str(error))
            if direct_peer:
                try: self.cleanup_remote_direct(preferred=direct_peer)
                except Exception as error: self.log("direct_cleanup_error", error=str(error))
            self.stop_processes(direct)
            for child in list(self.children):
                if child.poll() is None: child.terminate()
                try: child.wait(timeout=3)
                except subprocess.TimeoutExpired: child.kill()
                self.children.remove(child)
            try: self.restore_impairment()
            except Exception as error: self.log("restore_error", error=str(error))
            time.sleep(3)

    def restoration_report(self, errors):
        local_router = self.run_common(["systemctl", "--user", "show", "rmw-multipath-router.service", "-p", "ActiveState", "-p", "NRestarts"], capture_output=True).stdout
        remote_router = self.remote_common("systemctl --user show rmw-multipath-router.service -p ActiveState -p NRestarts", capture_output=True).stdout
        report = {"status": "PASS" if not errors else "FAIL", "errors": errors,
            "local_netem_state_absent": not LOCAL_NETEM_STATE.exists(),
            "remote_netem": json.loads(self.remote_root(["status"], capture_output=True).stdout),
            "router": {"control": local_router, "robot": remote_router},
            "finished_at": time.time()}
        (OUT / "restoration.json").write_text(json.dumps(report, indent=2) + "\n"); return report

    def run_all(self):
        final_errors = []; status = "FAIL"
        try:
            self.sync_remote(); preflight = self.preflight(self.args.smoke)
            if self.args.smoke:
                smoke_trials = [
                    {"id": f"smoke-exp1-direct-{path}", "experiment": 1, "transport": "direct",
                     "direct_path": path, "load_mbps": 2, "rate_mbit": 10, "repeat": 0}
                    for path in PATH_ADDRESSES
                ] + [
                    {"id": f"smoke-exp1-{transport}", "experiment": 1, "transport": transport,
                     "direct_path": None, "load_mbps": 2, "rate_mbit": 10, "repeat": 0}
                    for transport in ("mptcp", "mpquic")
                ] + [
                    {"id": f"smoke-exp2-{transport}-on", "experiment": 2, "transport": transport,
                     "priority": True, "rate_mbit": 10, "repeat": 0}
                    for transport in ("mptcp", "mpquic", "mixed")
                ]
                # Five seconds of settling on each side is required when a
                # transport variant creates four independent Zenoh links.
                results = [self.run_trial(trial, 5, 10, 5, smoke=True) for trial in smoke_trials]
                status = "PASS" if all(row["status"] == "PASS" for row in results) else "FAIL"
                (OUT / "smoke/summary.json").write_text(json.dumps({"status": status, "trials": results}, indent=2) + "\n")
            else:
                trials = self.plan(); total = len(trials)
                for index, trial in enumerate(trials, 1):
                    if self.stop or time.time() + self.args.warmup + self.args.measure + self.args.cooldown + 180 > self.deadline:
                        self.log("matrix_stopped", completed=index-1, total=total, reason="signal_or_deadline"); break
                    self.log("trial_start", trial=trial["id"], index=index, total=total)
                    self.run_trial(trial, self.args.warmup, self.args.measure, self.args.cooldown)
                completed = sum((OUT / "raw" / trial["id"] / "DONE").exists() for trial in trials)
                status = "PASS" if completed == total else "PARTIAL"
                (OUT / "matrix-state.json").write_text(json.dumps({"status": status, "completed": completed, "total": total,
                    "seed": SEED, "started_at": self.started, "finished_at": time.time()}, indent=2) + "\n")
        except Exception as error:
            final_errors.append(type(error).__name__ + ": " + str(error)); self.log("fatal_error", error=final_errors[-1])
        finally:
            try: self.restore_impairment()
            except Exception as error: final_errors.append("impairment: " + str(error))
            try: self.restore_router()
            except Exception as error: final_errors.append("router: " + str(error))
            try: self.restoration_report(final_errors)
            except Exception as error: final_errors.append("restoration report: " + str(error))
            if not self.args.smoke:
                try: self.run(["python3", str(ROOT / "tests/summarize_long_performance_evaluation.py")], timeout=300)
                except Exception as error: final_errors.append("summarizer: " + str(error))
            try: self.remote_root(["finalize"], capture_output=True)
            except Exception as error: final_errors.append("remote finalize: " + str(error))
            self.log("finished", status=status if not final_errors else "PARTIAL", errors=final_errors)
        return 0 if status == "PASS" and not final_errors else (0 if status == "PARTIAL" else 1)


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--warmup", type=float, default=10); parser.add_argument("--measure", type=float, default=60)
    parser.add_argument("--cooldown", type=float, default=10); parser.add_argument("--max-hours", type=float, default=9.5)
    args = parser.parse_args()
    if not args.smoke and (args.warmup, args.measure, args.cooldown) != (10, 60, 10):
        raise ValueError("publication matrix requires 10/60/10 second phases")
    if not .1 <= args.max_hours <= 9.75: raise ValueError("max-hours must leave restoration time")
    return Evaluation(args).run_all()


if __name__ == "__main__": raise SystemExit(main())
