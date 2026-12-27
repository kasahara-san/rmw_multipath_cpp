#!/usr/bin/env python3
"""Normal v3 launch, duplicate rejection, stop, and restart integration."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time

import json5


ROOT = Path(__file__).resolve().parents[1]


class Agent:
    def __init__(self, path):
        self.path = Path(path)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.stop = False
        self.requests = []

    def run(self):
        try:
            self.path.unlink(missing_ok=True)
            self.server.bind(str(self.path))
            self.server.listen(4)
            self.server.settimeout(.2)
            while not self.stop:
                try:
                    connection, _ = self.server.accept()
                except socket.timeout:
                    continue
                with connection:
                    header = connection.recv(4)
                    if len(header) != 4:
                        continue
                    length = struct.unpack("!I", header)[0]
                    data = bytearray()
                    while len(data) < length:
                        data.extend(connection.recv(length - len(data)))
                    request = json.loads(data)
                    self.requests.append(request)
                    value = {"state": "WAITING_FOR_PEER", "peers": {},
                             "observed_at": time.time(), "expires_at": time.time() + 5}
                    response = json.dumps({"ok": True, "value": value}).encode()
                    connection.sendall(struct.pack("!I", len(response)) + response)
        finally:
            self.server.close()
            self.path.unlink(missing_ok=True)


def main():
    evidence = Path(os.environ.get("RMW_MULTIPATH_LAUNCH_EVIDENCE",
        ROOT / "evidence/redesign-launcher-live-20261206"))
    if evidence.exists():
        evidence.rename(evidence.with_name(evidence.name + "-previous-" + str(time.time_ns())))
    evidence.mkdir(parents=True)
    report = {"status": "FAIL", "scope": __doc__.strip()}
    processes = []
    with tempfile.TemporaryDirectory(prefix="rmw-multipath-launch-") as temporary:
        temporary = Path(temporary)
        runtime = temporary / "runtime"
        agent = Agent(temporary / "omr.sock")
        thread = threading.Thread(target=agent.run, daemon=True)
        thread.start()
        end = time.monotonic() + 3
        while not agent.path.exists() and time.monotonic() < end:
            time.sleep(.01)
        source = json5.loads((ROOT / "tests/fixtures/minimal.json5").read_text())
        source["omr"]["control_socket"] = str(agent.path)
        source["zenoh"] = {"local_socket": "auto", "multicast_scouting": False}
        config = temporary / "config.json5"
        config.write_text(json.dumps(source))
        setup = subprocess.check_output(["/bin/bash", "-lc",
            "source /opt/ros/humble/setup.bash; "
            f"source {ROOT / 'install/setup.bash'}; env -0"])
        environment = {row.split(b"=", 1)[0].decode(): row.split(b"=", 1)[1].decode()
                       for row in setup.split(b"\0") if b"=" in row}
        environment.update(XDG_RUNTIME_DIR=str(runtime),
            RMW_MULTIPATH_CONFIG_FILE=str(config), RMW_IMPLEMENTATION="rmw_multipath_cpp")

        def start(name):
            log = (evidence / (name + ".log")).open("w")
            process = subprocess.Popen(["ros2", "run", "rmw_multipath_cpp", "rmw_zenohd"],
                env=environment, stdout=log, stderr=subprocess.STDOUT)
            processes.append((process, log))
            publication = runtime / "rmw_multipath/default.json"
            end = time.monotonic() + 12
            while time.monotonic() < end:
                if process.poll() is not None:
                    raise RuntimeError(f"{name} Router exited: {process.returncode}")
                try:
                    value = json.loads(publication.read_text())
                    router_pid = value.get("router_pid")
                    if type(router_pid) is int and Path(f"/proc/{router_pid}").exists():
                        return process, value
                except (OSError, ValueError):
                    pass
                time.sleep(.05)
            raise TimeoutError(f"{name} publication was not ready")

        try:
            first, first_publication = start("first")
            duplicate = subprocess.run(["ros2", "run", "rmw_multipath_cpp", "rmw_zenohd"],
                env=environment, text=True, capture_output=True, timeout=10)
            (evidence / "duplicate.log").write_text(duplicate.stdout + duplicate.stderr)
            if duplicate.returncode != 2 or "already running" not in duplicate.stderr:
                raise RuntimeError("duplicate Router was not rejected")
            stopped = subprocess.run(["bash", str(ROOT / "bringup/stop.sh")], env=environment,
                text=True, capture_output=True, timeout=10)
            (evidence / "stop-first.log").write_text(stopped.stdout + stopped.stderr)
            if stopped.returncode:
                raise RuntimeError("normal stop failed")
            first.wait(timeout=10)
            second, second_publication = start("second")
            stopped = subprocess.run(["bash", str(ROOT / "bringup/stop.sh")], env=environment,
                text=True, capture_output=True, timeout=10)
            (evidence / "stop-second.log").write_text(stopped.stdout + stopped.stderr)
            if stopped.returncode:
                raise RuntimeError("stop after restart failed")
            second.wait(timeout=10)
            if first_publication["router_pid"] == second_publication["router_pid"]:
                raise RuntimeError("restart did not create a new Router process")
            if len([request for request in agent.requests if request["operation"] == "apply"]) != 2:
                raise RuntimeError("OMR apply count differs from successful starts")
            report.update(status="PASS", first_wrapper_pid=first.pid, second_wrapper_pid=second.pid,
                first_router_pid=first_publication["router_pid"],
                second_router_pid=second_publication["router_pid"],
                duplicate_returncode=duplicate.returncode,
                omr_apply_requests=len(agent.requests),
                first_router_id=first_publication["router_id"],
                second_router_id=second_publication["router_id"],
                one_user_json5="temporary copy derived from tests/fixtures/minimal.json5",
                normal_command="ros2 run rmw_multipath_cpp rmw_zenohd")
        except Exception as error:
            report["error"] = type(error).__name__ + ": " + str(error)
        finally:
            for process, log in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                log.close()
            agent.stop = True
            thread.join(timeout=2)
    (evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return report["status"] != "PASS"


if __name__ == "__main__":
    raise SystemExit(main())
