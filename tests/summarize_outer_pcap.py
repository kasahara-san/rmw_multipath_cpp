#!/usr/bin/env python3
"""Summarize IPv4 TCP or UDP flows without loading a classic pcap into RAM."""

import argparse
import json
from pathlib import Path
import struct


def summarize(source: Path, transport_protocol: str, transport_port: int) -> dict:
    with source.open("rb") as stream:
        header = stream.read(24)
        magic = header[:4]
        if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
            endian = "<"
        elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
            endian = ">"
        else:
            raise ValueError("not a classic pcap file")
        linktype = struct.unpack_from(endian + "I", header, 20)[0]
        layouts = {1: (12, 14), 113: (14, 16), 276: (0, 20)}
        if linktype not in layouts:
            raise ValueError(f"unsupported pcap link type: {linktype}")
        protocol_offset, ip_offset = layouts[linktype]
        nanoseconds = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
        flows: dict[str, dict[str, int]] = {}
        protocol_number = {"tcp": 6, "udp": 17}[transport_protocol]
        packets = ip_bytes = udp_bytes = 0
        first_unix = last_unix = None
        while packet_header := stream.read(16):
            seconds, fraction, captured, _original = struct.unpack(
                endian + "IIII", packet_header
            )
            frame = stream.read(captured)
            if len(frame) != captured:
                raise ValueError("truncated pcap packet")
            if (
                len(frame) < ip_offset + 28
                or frame[protocol_offset : protocol_offset + 2] != b"\x08\x00"
            ):
                continue
            ip = frame[ip_offset:]
            ip_header_length = (ip[0] & 0x0F) * 4
            if ip[9] != protocol_number or len(ip) < ip_header_length + 8:
                continue
            source_port, destination_port = struct.unpack_from("!HH", ip, ip_header_length)
            if transport_port not in (source_port, destination_port):
                continue
            ip_length = struct.unpack_from("!H", ip, 2)[0]
            udp_length = (
                struct.unpack_from("!H", ip, ip_header_length + 4)[0]
                if transport_protocol == "udp"
                else None
            )
            source_ip = ".".join(map(str, ip[12:16]))
            destination_ip = ".".join(map(str, ip[16:20]))
            flow = flows.setdefault(
                f"{source_ip}->{destination_ip}", {"packets": 0, "ip_bytes": 0}
            )
            flow["packets"] += 1
            flow["ip_bytes"] += ip_length
            packets += 1
            ip_bytes += ip_length
            if udp_length is not None:
                flow["udp_bytes"] = flow.get("udp_bytes", 0) + udp_length
                udp_bytes += udp_length
            timestamp = seconds + fraction / (1e9 if nanoseconds else 1e6)
            first_unix = timestamp if first_unix is None else min(first_unix, timestamp)
            last_unix = timestamp if last_unix is None else max(last_unix, timestamp)
    report = {
        "source": str(source),
        "pcap_bytes": source.stat().st_size,
        "linktype": linktype,
        "first_unix": first_unix,
        "last_unix": last_unix,
        "transport_protocol": transport_protocol,
        "transport_port": transport_port,
        "packets": packets,
        "ip_bytes": ip_bytes,
        "flows": flows,
    }
    if transport_protocol == "udp":
        report["udp_bytes"] = udp_bytes
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pcap", type=Path)
    ports = parser.add_mutually_exclusive_group(required=True)
    ports.add_argument("--udp-port", type=int)
    ports.add_argument("--tcp-port", type=int)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    protocol = "udp" if args.udp_port is not None else "tcp"
    port = args.udp_port if args.udp_port is not None else args.tcp_port
    report = summarize(args.pcap, protocol, port)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
