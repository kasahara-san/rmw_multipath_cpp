"""Fresh root-managed L2 endpoints, advertised through authenticated HTTPS.

These are candidate transport addresses owned by the certified peer. Neither
this inventory nor a successful HTTPS probe proves a native VPN data path.
"""
import ipaddress
import json
import math
from pathlib import Path
import re
import time

SOURCES = (('/run/multipath-omr-links/status.json', 'omr_client'),
           ('/run/multipath-server-l2/status.json', 'omr_server_namespace'))
MANAGED_ENDPOINT_LEASE_SECONDS = 30


def advertised(interfaces, sources=SOURCES, routed_endpoints=()):
    physical = {row['interface']: row for row in interfaces}
    now = time.time(); result = []
    for path, provider in sources:
        try:
            path = Path(path)
            stat = path.stat()
            if stat.st_uid != 0 or stat.st_mode & 0o022 or stat.st_size > 65536:
                continue
            data = json.loads(path.read_text())
            if not 0 <= now-data['acquired_at'] <= min(data['ttl_seconds'], 10):
                continue
            for link in data['links'][:32]:
                parent = physical.get(link['interface'])
                if not parent or not link['carrier'] or not link.get('guest_interface'):
                    continue
                if link.get('parent_ifindex', parent['ifindex']) != parent['ifindex']:
                    continue
                if link.get('parent_mac', parent['mac']) != parent['mac']:
                    continue
                for value in link['guest_addresses'][:8]:
                    address = ipaddress.IPv4Address(value)
                    if not address.is_link_local:
                        continue  # This provider currently supplies RFC3927 only.
                    row = dict(provider=provider, address=str(address),
                        interface=link['guest_interface'], parent_interface=parent['interface'],
                        physical_id=parent['physical_id'], acquired_at=data['acquired_at'],
                        # The source must be fresh when signed into a manifest.
                        # The authenticated proof may retain that endpoint for
                        # two complete four-path discovery cycles.  Local
                        # carrier loss is still removed by the live inventory.
                        expires_at=data['acquired_at']+MANAGED_ENDPOINT_LEASE_SECONDS,
                        native_path_validation='UNMEASURED')
                    if row not in result:
                        result.append(row)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    # Routed/NAT endpoints are an explicit root-owned delegation.  They are
    # never inferred from a default route and are published only while their
    # physical parent is present in the fresh interface inventory.
    for endpoint in routed_endpoints:
        try:
            if set(endpoint) != {'interface', 'address'}:
                continue
            parent = physical.get(endpoint['interface'])
            address = ipaddress.IPv4Address(endpoint['address'])
            if (not parent or address.is_private or address.is_link_local or
                    address.is_loopback or address.is_multicast or address.is_unspecified):
                continue
            result.append(dict(provider='omr_routed_server', address=str(address),
                interface=parent['interface'], parent_interface=parent['interface'],
                physical_id=parent['physical_id'], acquired_at=now,
                expires_at=now+MANAGED_ENDPOINT_LEASE_SECONDS,
                native_path_validation='UNMEASURED'))
        except (ValueError, KeyError, TypeError):
            continue
    return result


def remote_candidates(manifest, physical_id, now=None):
    """Validate a bounded inventory from the already authenticated TLS peer.

    The endpoint times are stamped with the peer's clock.  They are compared
    with the manifest's own acquired_at (same clock) rather than with ours, so
    a clock offset between the two hosts cannot make a fresh endpoint look
    "from the future" or stale.  The accepted rows are returned in our clock:
    acquired_at = now - age, expires_at = now + remaining lease.  Manifests
    without a usable acquired_at fall back to our own clock."""
    now = time.time() if now is None else now
    reference = manifest.get('acquired_at')
    if (not isinstance(reference, (int, float)) or isinstance(reference, bool)
            or not math.isfinite(reference)):
        reference = now
    result = []
    for row in manifest.get('managed_endpoints', [])[:64]:
        try:
            providers = {p for _, p in SOURCES} | {'omr_routed_server'}
            if row['physical_id'] != physical_id or row['provider'] not in providers:
                continue
            age = reference-row['acquired_at']
            remaining = row['expires_at']-reference
            if (not 0 <= age <= 10 or not 0 < remaining or not row['expires_at'] <=
                    row['acquired_at']+MANAGED_ENDPOINT_LEASE_SECONDS):
                continue
            address = ipaddress.IPv4Address(row['address'])
            if row['provider'] == 'omr_routed_server':
                if (address.is_private or address.is_link_local or address.is_loopback or
                        address.is_multicast or address.is_unspecified):
                    continue
            elif not address.is_link_local:
                continue
            for key in ('interface', 'parent_interface'):
                if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', row[key]):
                    raise ValueError('invalid managed interface name')
            result.append(dict({key: row[key] for key in ('provider', 'address', 'interface',
                'parent_interface', 'physical_id')}, acquired_at=now-age, expires_at=now+remaining))
        except (ValueError, KeyError, TypeError):
            continue
    return result
