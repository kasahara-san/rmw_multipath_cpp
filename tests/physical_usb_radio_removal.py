#!/usr/bin/env python3
"""Detach real USB data adapters and verify authenticated-path recovery.

This is a kernel USB-driver detach/rebind of the physical radios.  It is
stronger than packet loss or an administrative carrier-down test, but it is
still distinguishable from a person physically extracting the USB plug.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time


STATUS = Path("/run/multipath-peer-network/status.json")


def selected():
    data = json.loads(STATUS.read_text())
    age = time.time() - data["acquired_at"]
    if age > data["ttl_seconds"]:
        raise RuntimeError(f"peer status is stale by {age:.3f}s")
    return sorted({row["parent_interface"] for row in data["selected_paths"]})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--interfaces", nargs="+", required=True)
    p.add_argument("--router-pid", type=int, required=True)
    p.add_argument("--dwell", type=float, default=14.0)
    p.add_argument("--timeout", type=float, default=75.0)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    if os.geteuid():
        raise PermissionError("USB detach requires root")
    if len(set(a.interfaces)) != len(a.interfaces) or len(a.interfaces) < 2:
        raise ValueError("at least two distinct interfaces are required")

    defaults = {row["dev"] for row in json.loads(subprocess.check_output(
        ["ip", "-j", "route", "show", "default"], text=True))}
    if defaults.intersection(a.interfaces):
        raise RuntimeError("a management/default interface was selected")

    devices = {}
    for interface in a.interfaces:
        device = (Path("/sys/class/net") / interface / "device").resolve()
        driver = (device / "driver").resolve()
        if "/usb" not in str(device) or not (driver / "unbind").exists() or not (driver / "bind").exists():
            raise RuntimeError(f"{interface} is not a bindable USB device: {device}")
        devices[interface] = {"device": device.name, "driver": str(driver)}

    report = {
        "status": "FAIL",
        "scope": __doc__,
        "interfaces": devices,
        "router_pid_before": a.router_pid,
        "initial_selected_paths": selected(),
        "events": [],
    }
    if set(report["initial_selected_paths"]) != set(a.interfaces):
        raise RuntimeError(f"initial selected paths do not match test adapters: {report['initial_selected_paths']}")

    detached = set()

    def sample(stage):
        row = {"stage": stage, "wall_time": time.time(), "selected_paths": selected()}
        report["events"].append(row)
        return set(row["selected_paths"])

    def wait_for(expected, stage):
        deadline = time.monotonic() + a.timeout
        while True:
            current = sample(stage)
            if current == set(expected):
                return time.time()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{stage}: expected {sorted(expected)}, got {sorted(current)}")
            time.sleep(.4)

    def unbind(interface):
        row = devices[interface]
        Path(row["driver"], "unbind").write_text(row["device"])
        detached.add(interface)

    def bind(interface):
        if interface not in detached:
            return
        row = devices[interface]
        Path(row["driver"], "bind").write_text(row["device"])
        detached.remove(interface)

    try:
        trials = [[interface] for interface in a.interfaces] + [list(a.interfaces)]
        for index, group in enumerate(trials, 1):
            trial = {"index": index, "detached": group, "started_at": time.time()}
            report.setdefault("trials", []).append(trial)
            for interface in group:
                unbind(interface)
            expected = set(a.interfaces) - set(group)
            trial["absence_observed_at"] = wait_for(expected, f"trial-{index}-detached")
            time.sleep(a.dwell)
            for interface in reversed(group):
                bind(interface)
            trial["rebound_at"] = time.time()
            trial["recovered_at"] = wait_for(a.interfaces, f"trial-{index}-recovery")
            trial["recovery_seconds"] = trial["recovered_at"] - trial["rebound_at"]
        os.kill(a.router_pid, 0)
        report.update(
            status="PASS",
            final_selected_paths=selected(),
            router_pid_after=a.router_pid,
            router_pid_preserved=True,
        )
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
    finally:
        restoration = []
        for interface in reversed(a.interfaces):
            if interface in detached:
                try:
                    bind(interface)
                    restoration.append({"interface": interface, "restored": True})
                except Exception as error:
                    restoration.append({"interface": interface, "restored": False, "error": str(error)})
        report["restoration"] = restoration
        a.output.parent.mkdir(parents=True, exist_ok=True)
        a.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "events"}, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
