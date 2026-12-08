#!/usr/bin/env python3
"""Bounded socket payload verification with TOS set before TCP connect."""
import argparse
import json
import socket
import threading
import time


def server(address, port, mptcp=False):
    def udp():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((address, port))
            while True:
                data, peer = s.recvfrom(2048)
                if not data or data[0] > 63:
                    continue
                s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, data[0] << 2)
                s.sendto(data, peer)

    def connection(s):
        with s:
            s.settimeout(10)
            while True:
                data = s.recv(65536)
                if not data:
                    break
                if data[0] > 63:
                    break
                s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, data[0] << 2)
                s.sendall(data)

    if not mptcp:
        threading.Thread(target=udp, daemon=True).start()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM,
                       socket.IPPROTO_MPTCP if mptcp else 0) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((address, port)); s.listen()
        while True:
            client, _ = s.accept()
            threading.Thread(target=connection, args=(client,), daemon=True).start()


def client(a):
    size = 1024 if a.protocol == 'udp' else 4096
    payload = bytes([a.dscp])*size
    started = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM if a.protocol == 'udp' else socket.SOCK_STREAM) as s:
        s.settimeout(5)
        # Reliable WAN classification is fixed at flow creation; changing
        # only data packets after SYN does not retag an established stream.
        s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, a.dscp << 2)
        s.connect((a.address, a.port))
        if getattr(a, 'bulk', False):
            if a.protocol != 'tcp':
                raise ValueError('bulk verification requires TCP')
            errors = []
            def receive():
                try:
                    remaining = size*a.count
                    while remaining:
                        data = s.recv(min(65536, remaining))
                        if not data or data != bytes([a.dscp])*len(data):
                            raise RuntimeError('bulk payload mismatch or premature EOF')
                        remaining -= len(data)
                except Exception as error:
                    errors.append(error)
            reader = threading.Thread(target=receive)
            reader.start()
            for _ in range(a.count):
                s.sendall(payload)
            reader.join(15)
            if reader.is_alive():
                raise TimeoutError('bulk echo did not finish')
            if errors:
                raise errors[0]
            return dict(bytes_sent=size*a.count, bytes_received=size*a.count,
                protocol=a.protocol, dscp=a.dscp, payload_verified=True,
                seconds=time.monotonic()-started, tos_before_connect=True, bulk=True)
        for _ in range(a.count):
            s.sendall(payload)
            data = b''
            while len(data) < size:
                piece = s.recv(size-len(data))
                if not piece:
                    raise RuntimeError('peer closed before the echo completed')
                data += piece
            if data != payload:
                raise RuntimeError('received payload differs from the transmitted bytes')
    return dict(bytes_sent=size*a.count, bytes_received=size*a.count,
                protocol=a.protocol, dscp=a.dscp, payload_verified=True,
                seconds=time.monotonic()-started, tos_before_connect=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('role', choices=['server', 'client'])
    p.add_argument('--address', required=True)
    p.add_argument('--port', type=int, required=True)
    p.add_argument('--protocol', choices=['tcp', 'udp'], default='tcp')
    p.add_argument('--dscp', type=int, default=0)
    p.add_argument('--count', type=int, default=256)
    p.add_argument('--bulk', action='store_true', help='Concurrent TCP upload/download verification')
    p.add_argument('--mptcp', action='store_true', help='Use the native kernel MPTCP listener for the separate path-manager test')
    a = p.parse_args()
    if not 0 <= a.dscp <= 63 or not 1 <= a.count <= 4096:
        raise ValueError('bounded DSCP/count required')
    if a.role == 'server':
        server(a.address, a.port, a.mptcp)
    else:
        print(json.dumps(client(a)))


if __name__ == '__main__':
    main()
