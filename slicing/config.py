"""Slice spec -> queue configuration.

Targets in a spec are data rates (what iperf measures). Queues shape wire
rates, which include Ethernet/IP/TCP headers, so every rate is scaled up.
"""

# A full TCP segment: 1448 bytes of data travel in a 1514-byte Ethernet frame
WIRE_OVERHEAD = 1514 / 1448


def wire_mbps(data_mbps: float, link_mbps: float) -> float:
    """Queue rate needed to carry `data_mbps` of data, never above the link."""
    return min(data_mbps * WIRE_OVERHEAD, link_mbps)
