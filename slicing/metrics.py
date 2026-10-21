"""Prometheus metrics of the live network, served on :8000/metrics.

Prometheus scrapes them and Grafana draws them (monitoring/). Rates are data
rates in Mbit/s, the same unit as slice targets.
"""

from contextlib import suppress

from prometheus_client import Counter, Gauge, start_http_server

from slicing.config import offered_load_mbps

METRICS_PORT = 8000
LOST_PING_MS = 1000  # lost pings make p95 infinite; graphs show them as 1 s

THROUGHPUT = Gauge("slice_throughput_mbps", "Data rate the slice gets now", ["slice"])
GUARANTEED = Gauge("slice_guaranteed_mbps", "Bandwidth guaranteed to the slice", ["slice"])
OFFERED = Gauge("slice_offered_mbps", "Steady rate a paced slice sends", ["slice"])
LATENCY = Gauge("slice_latency_p95_ms", "p95 round-trip time, last 10 s", ["slice"])
LATENCY_TARGET = Gauge("slice_latency_target_ms", "Latency the slice must stay under", ["slice"])
OK = Gauge("slice_ok", "1 if the slice meets all its targets right now", ["slice"])
PATH = Gauge(
    "slice_path_info", "Path a slice is routed over (value is always 1)", ["slice", "path"]
)
BEST_EFFORT = Gauge("best_effort_mbps", "Data rate left for best-effort traffic", ["path"])
LINK = Gauge("link_capacity_mbps", "Rate of each path")
CHANGES = Counter(
    "live_slice_changes", "Slices applied to or removed from the network", ["slice", "action"]
)

PER_SLICE = (THROUGHPUT, GUARANTEED, OFFERED, LATENCY, LATENCY_TARGET, OK)


def serve(link_mbps: float) -> None:
    start_http_server(METRICS_PORT)
    LINK.set(link_mbps)


def measured(row: dict) -> bool:
    """True once the slice has warmed up and every number it is judged on is measured."""
    if row.get("starting") or row["rate_mbps"] is None:
        return False
    return row["spec"].max_latency_ms is None or row["latency_p95_ms"] is not None


def update(rows: list[dict], best_effort_mbps: dict[str, float | None], gone: list[str]) -> None:
    """rows: LiveNetwork.status(); gone: slices removed since the last update."""
    for name in gone:
        for gauge in PER_SLICE:
            with suppress(KeyError):  # this gauge never had a value for the slice
                gauge.remove(name)
        for labels in [m.labels for m in PATH.collect()[0].samples if m.labels["slice"] == name]:
            PATH.remove(labels["slice"], labels["path"])
    for r in rows:
        s, name = r["spec"], r["spec"].name
        GUARANTEED.labels(name).set(s.min_bandwidth_mbps)
        if measured(r):  # no data yet is not the same as failing
            OK.labels(name).set(int(r["ok"]))
        if r["rate_mbps"] is not None:
            THROUGHPUT.labels(name).set(r["rate_mbps"])
        PATH.labels(name, r.get("path") or "default").set(1)
        if (offered := offered_load_mbps(s)) is not None:
            OFFERED.labels(name).set(offered)
        if s.max_latency_ms is not None:
            LATENCY_TARGET.labels(name).set(s.max_latency_ms)
            if r["latency_p95_ms"] is not None:
                LATENCY.labels(name).set(min(r["latency_p95_ms"], LOST_PING_MS))
    for path, mbps in best_effort_mbps.items():
        if mbps is not None:
            BEST_EFFORT.labels(path).set(mbps)


def record_change(slice_name: str, action: str) -> None:
    CHANGES.labels(slice_name, action).inc()
