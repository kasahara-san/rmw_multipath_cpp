#!/usr/bin/env python3
"""Forced-command SSH gate for the unattended evaluation's remote netem.

Install this script only in /run and bind it to a fresh, restricted SSH key.
It accepts path aliases and bounded numeric values; it never accepts interface
names, shell fragments, paths or arbitrary commands.
"""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys


# remote-install replaces the placeholder with the robot checkout path.
ROOT = "__RMW_MULTIPATH_ROOT__"
TOOL = ROOT + "/bringup/network-impair.py"
CONFIG = ROOT + "/tests/fixtures/performance-evaluation-paths.json"
STATE = "/run/rmw-long-evaluation-robot-netem/state.json"
PATHS = {"wifi1", "wifi2", "rajant"}


def bounded_float(value, low, high):
    result = float(value)
    if not low <= result <= high: raise argparse.ArgumentTypeError("value outside bound")
    return result


def main():
    tokens = shlex.split(os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    if not tokens: return 2
    if tokens == ["finalize"]:
        subprocess.run(["python3", TOOL, "--config", CONFIG, "--state", STATE, "restore"], check=False)
        subprocess.run(["systemctl", "stop", "--no-block", "rmw-long-evaluation-remote-guard.service"], check=False)
        return 0
    parser = argparse.ArgumentParser(prog="remote-evaluation-gate")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list"); sub.add_parser("status"); restore = sub.add_parser("restore")
    restore.add_argument("--path", action="append", choices=sorted(PATHS), default=[])
    apply = sub.add_parser("apply"); apply.add_argument("--path", action="append", choices=sorted(PATHS), required=True)
    apply.add_argument("--rate-mbit", type=lambda x: bounded_float(x, .5, 100))
    apply.add_argument("--delay-ms", type=lambda x: bounded_float(x, 0, 1000))
    apply.add_argument("--jitter-ms", type=lambda x: bounded_float(x, 0, 500))
    apply.add_argument("--loss-percent", type=lambda x: bounded_float(x, 0, 100))
    apply.add_argument("--append", action="store_true")
    try: args = parser.parse_args(tokens)
    except SystemExit as error: return int(error.code)
    command = ["python3", TOOL, "--config", CONFIG, "--state", STATE, args.command]
    if args.command == "apply":
        for path in args.path: command += ["--path", path]
        for option in ("rate_mbit", "delay_ms", "jitter_ms", "loss_percent"):
            value = getattr(args, option)
            if value is not None: command += ["--" + option.replace("_", "-"), str(value)]
        if args.append: command.append("--append")
    elif args.command == "restore":
        for path in args.path: command += ["--path", path]
    return subprocess.run(command).returncode


if __name__ == "__main__":
    raise SystemExit(main())
