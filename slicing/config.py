"""Slice spec -> default queue configuration.

Targets in a spec are data rates (what iperf measures). Queues shape wire
rates, which include Ethernet/IP/TCP headers, so every rate is scaled up.
"""

from slicing.spec import QueueConfig, SliceSpec

# A full TCP segment: 1448 bytes of data travel in a 1514-byte Ethernet frame
WIRE_OVERHEAD = 1514 / 1448


def wire_mbps(data_mbps: float, link_mbps: float) -> float:
    """Queue rate needed to carry `data_mbps` of data, never above the link."""
    return min(data_mbps * WIRE_OVERHEAD, link_mbps)


def default_queue(spec: SliceSpec, link_mbps: float) -> QueueConfig:
    """First guess: the targets converted to wire rates. Uncapped slices may use the link."""
    cap = spec.max_bandwidth_mbps
    return QueueConfig(
        min_mbps=wire_mbps(spec.min_bandwidth_mbps, link_mbps),
        max_mbps=wire_mbps(cap, link_mbps) if cap else link_mbps,
    )
