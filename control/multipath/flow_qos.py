"""Reflect per-subflow TCP DSCP using native nftables dynamic tuple sets.

tcp_reflect_tos alone does not propagate the class to every server-side
MPTCP MP_JOIN subflow. These narrow rules use each received tuple's DSCP,
without reserving or overwriting OMR's packet/connection mark bits.
"""
import json
from pathlib import Path
from .omr_links import Links, root_file


class ServerFlowQoS:
    table='multipath_ss_reflect'

    def __init__(self, state, namespace, nft, port):
        if type(port) is not int or not 1024<=port<=65535:
            raise ValueError('invalid enrolled encrypted TCP port')
        self.owner=Path(state)/'ss-reflection-owner.json'
        self.namespace=namespace;self.nft=nft;self.port=port

    def batch(self):
        table=self.table
        lines=[f'add table ip {table}',
            f'add chain ip {table} input {{ type filter hook prerouting priority -140; policy accept; }}',
            f'add chain ip {table} output {{ type route hook output priority -140; policy accept; }}',
            f'add chain ip {table} reset_tuple',
            f'add rule ip {table} input tcp dport {self.port} tcp flags & (syn | ack) == syn jump reset_tuple']
        # Explicit sets avoid an nft payload bitfield/map assignment not
        # supported by the deployed nft CLI/kernel combination. Bound state
        # expires after idle; ACK traffic refreshes active TCP tuples.
        for dscp in range(64):
            name=f'flows_{dscp}'
            lines.extend([
                f'add set ip {table} {name} {{ type ipv4_addr . inet_service . ipv4_addr . inet_service; flags dynamic,timeout; timeout 60s; size 4096; }}',
                # A new connection may reuse a recently closed TCP tuple.
                # Clear every previous class before recording its new SYN.
                f'add rule ip {table} reset_tuple delete @{name} {{ ip daddr . tcp dport . ip saddr . tcp sport }}',
                f'add rule ip {table} input tcp dport {self.port} ip dscp {dscp} update @{name} {{ ip daddr . tcp dport . ip saddr . tcp sport timeout 60s }}',
                f'add rule ip {table} output tcp sport {self.port} ip saddr . tcp sport . ip daddr . tcp dport @{name} ip dscp set {dscp}'])
        return '\n'.join(lines)+'\n'

    def reconcile(self):
        expected=dict(namespace=self.namespace(),port=self.port,version=2,phase='COMMITTED')
        known=json.loads(root_file(self.owner,True).read_text()) if self.owner.exists() else None
        import subprocess
        try:
            self.nft('-j','list','table','ip',self.table)
            present=True
        except subprocess.CalledProcessError:
            present=False
        previous=dict(namespace=expected['namespace'],port=self.port,version=1)
        pending=dict(expected,phase='APPLYING')
        if present and known not in (expected,previous,pending):
            raise PermissionError('DSCP reflection table is owned by another manager')
        if not present or known!=expected:
            Links._write(self.owner,pending,0o600)
            batch=(f'delete table ip {self.table}\n' if present else '')+self.batch()
            self.nft('-c','-f','-',input=batch)
            self.nft('-f','-',input=batch)
            Links._write(self.owner,expected,0o600)
        return dict(state='RULES_CONFIGURED',port=self.port,
                    packet_verification='UNMEASURED',ttl_seconds=60)
