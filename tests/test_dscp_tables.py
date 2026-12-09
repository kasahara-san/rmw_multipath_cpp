"""The MQVPN patch must rank DSCP exactly as rmw_multipath assigns it.

MQVPN turns the inner DSCP of a classified flow into the RFC 9218 urgency of
its QUIC stream.  A different table silently inverts priorities (it once gave
the camera class, DSCP 18, a higher urgency than state, DSCP 26).
"""
import re
from pathlib import Path

from multipath.config import PRIORITY_DSCP

PATCH = Path(__file__).resolve().parents[1] / 'patches/mqvpn-omr-qos-paths.patch'


def _packet_qos_header():
    text = PATCH.read_text()
    start = text.index('+++ b/src/packet_qos.h')
    end = text.index('diff --git', start)
    return text[start:end]


def test_dscp_to_urgency_matches_priorities():
    header = _packet_qos_header()
    cases = {int(d): int(u) for d, u in re.findall(r'case (\d+): return (\d+);', header)}
    assert cases.pop(48) == 0  # CS6: control traffic ahead of every class
    assert cases == {dscp: priority for priority, dscp in PRIORITY_DSCP.items()}


def test_urgency_to_dscp_matches_priorities():
    header = _packet_qos_header()
    table = [int(x) for x in re.search(r'map\[8\] = \{([^}]*)\}', header).group(1).split(',')]
    assert table[0] == 48
    assert {u: d for u, d in enumerate(table) if u} == PRIORITY_DSCP
