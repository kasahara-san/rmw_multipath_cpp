#!/usr/bin/env python3
"""Dependency-free, interface-bound TCP capacity probe for enrolled data paths."""
import argparse
import json
from pathlib import Path
import socket
import time


def result(role, address, seconds, total, windows, started, error=None):
    elapsed = max(0.001, time.monotonic() - started)
    return {
        "schema_version": 1, "role": role, "address": address,
        "requested_seconds": seconds, "elapsed_seconds": elapsed,
        "bytes": total, "throughput_mbps": total * 8 / elapsed / 1e6,
        "one_second_mbps": [value * 8 / 1e6 for value in windows],
        "status": "FAIL" if error else "PASS", "error": error,
    }


def server(args):
    listener = socket.socket(); listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((args.bind, args.port)); listener.listen(1); listener.settimeout(args.seconds + 15)
    started = time.monotonic(); total = 0; windows = []; bucket = 0; mark = started
    error = None
    try:
        conn, _ = listener.accept(); conn.settimeout(2)
        with conn:
            while True:
                try: value = conn.recv(1024 * 1024)
                except socket.timeout:
                    if time.monotonic() - started > args.seconds + 5: break
                    continue
                if not value: break
                total += len(value); bucket += len(value)
                now = time.monotonic()
                while now - mark >= 1:
                    windows.append(bucket); bucket = 0; mark += 1
        if bucket: windows.append(bucket)
    except Exception as exc: error = type(exc).__name__ + ": " + str(exc)
    finally: listener.close()
    return result("server", args.bind, args.seconds, total, windows, started, error)


def client(args):
    sock = socket.socket(); sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
    sock.bind((args.bind, 0)); started = time.monotonic(); total = 0; windows = []; bucket = 0; mark = started
    # Keep each send below common Wi-Fi TCP windows.  A 256 KiB send combined
    # with a socket timeout can report a timeout after partial kernel progress
    # and severely understate capacity on a variable wireless path.
    error = None; payload = bytes(16 * 1024); send_timeouts = 0
    try:
        sock.settimeout(10); sock.connect((args.connect, args.port)); sock.settimeout(.5)
        started = mark = time.monotonic(); deadline = started + args.seconds
        while time.monotonic() < deadline:
            try: sent = sock.send(payload)
            except socket.timeout:
                send_timeouts += 1; sent = 0
            total += sent; bucket += sent
            now = time.monotonic()
            while now - mark >= 1:
                windows.append(bucket); bucket = 0; mark += 1
        if bucket: windows.append(bucket)
        try: sock.shutdown(socket.SHUT_WR)
        except OSError: pass
    except Exception as exc: error = type(exc).__name__ + ": " + str(exc)
    finally: sock.close()
    report = result("client", args.bind, args.seconds, total, windows, started, error)
    report["send_timeouts"] = send_timeouts
    return report


def main():
    parser = argparse.ArgumentParser(); parser.add_argument("role", choices=("server", "client"))
    parser.add_argument("--bind", required=True); parser.add_argument("--connect")
    parser.add_argument("--port", type=int, default=29880); parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--output", type=Path, required=True); args = parser.parse_args()
    if not 1 <= args.seconds <= 60 or not 1024 <= args.port <= 65535:
        raise ValueError("bounded probe parameters required")
    if args.role == "client" and not args.connect: raise ValueError("client requires --connect")
    report = server(args) if args.role == "server" else client(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n"); print(json.dumps(report))
    return int(report["status"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
