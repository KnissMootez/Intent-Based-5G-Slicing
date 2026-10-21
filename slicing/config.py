"""Slice spec -> default queue configuration.

Targets in a spec are data rates (what iperf measures). Queues shape wire
rates, which include Ethernet/IP/TCP headers, so every rate is scaled up.
"""

import os

from slicing.spec import QueueConfig, SliceSpec

# Bottleneck link rate in Mbit/s; the one place it is set. Override: LINK_MBPS=1000 (laptop) or 10
LINK_MBPS = float(os.environ.get("LINK_MBPS", "100"))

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


def guaranteed_total(queues: list[QueueConfig]) -> float:
    """Sum of guaranteed wire rates. Above the link rate, not every guarantee can hold."""
    return sum(q.min_mbps for q in queues)


# Traffic model, shared by the test copy and the live network so both carry the
# same load. Latency-critical slices send steady traffic below their guarantee,
# like control traffic; every other slice is greedy and takes what it can get.
OPERATING_LOAD = 0.8

# Best-effort floods offer this multiple of the link rate. Anything above 1 keeps
# the best-effort queue full; more only burns CPU.
#
# Latency spikes seen during development (p95 3-26 ms on a 2 ms path) came from
# other workloads on the same machine, not from this network: on a quiet machine
# the same test gives p95 2.2 ms with every flood running (NOTES.md). Measure on a
# quiet machine; the test copy and the live network share its CPU.
FLOOD_FACTOR = 1.2

# Latency is measured over this many times the bandwidth test's duration: more
# pings give a steadier p95 (a longer window, not a retry).
LATENCY_WINDOW_FACTOR = 2


def offered_load_mbps(spec: SliceSpec) -> float | None:
    """Data rate a slice sends in operation; None = greedy (as fast as it is allowed)."""
    if spec.max_latency_ms is None:
        return None
    return spec.min_bandwidth_mbps * OPERATING_LOAD


def traffic_command(spec: SliceSpec, dst_ip: str, port: int) -> list[str]:
    """iperf3 client generating a slice's operating traffic (add -t for duration)."""
    cmd = ["iperf3", "-c", dst_ip, "-p", str(port)]
    if (load := offered_load_mbps(spec)) is not None:
        cmd += ["-u", "-b", f"{load:g}M"]  # paced UDP: never more than it needs
    return cmd
