from prometheus_client import REGISTRY

from slicing import metrics
from slicing.spec import SliceSpec

URLLC = SliceSpec(
    name="metrics-urllc",
    src_ip="10.0.0.1",
    dst_ip="10.0.0.2",
    queue_id=1,
    min_bandwidth_mbps=10,
    max_latency_ms=10,
)


def value(name, slice_name):
    return REGISTRY.get_sample_value(name, {"slice": slice_name})


def test_update_publishes_every_slice_metric():
    row = {"spec": URLLC, "rate_mbps": 7.9, "latency_p95_ms": 0.3, "ok": True}
    metrics.update([row], best_effort_mbps={"fast": 87.7}, gone=[])
    assert value("slice_throughput_mbps", "metrics-urllc") == 7.9
    assert value("slice_guaranteed_mbps", "metrics-urllc") == 10
    assert value("slice_offered_mbps", "metrics-urllc") == 8
    assert value("slice_latency_target_ms", "metrics-urllc") == 10
    assert value("slice_ok", "metrics-urllc") == 1
    assert REGISTRY.get_sample_value("best_effort_mbps", {"path": "fast"}) == 87.7


def test_removed_slice_disappears_from_the_dashboard():
    row = {"spec": URLLC, "rate_mbps": 7.9, "latency_p95_ms": 0.3, "ok": True}
    metrics.update([row], best_effort_mbps={"fast": 50}, gone=[])
    metrics.update([], best_effort_mbps={"fast": 90}, gone=["metrics-urllc"])
    assert value("slice_throughput_mbps", "metrics-urllc") is None
    assert value("slice_ok", "metrics-urllc") is None


def test_changes_are_counted_for_dashboard_markers():
    metrics.record_change("metrics-urllc", "applied")
    labels = {"slice": "metrics-urllc", "action": "applied"}
    assert REGISTRY.get_sample_value("live_slice_changes_total", labels) >= 1


def test_no_status_until_the_slice_has_been_measured():
    fresh = URLLC.model_copy(update={"name": "metrics-fresh"})
    metrics.update(
        [{"spec": fresh, "rate_mbps": None, "latency_p95_ms": None, "ok": False}], {"fast": 50}, []
    )
    assert value("slice_ok", "metrics-fresh") is None  # not shown as failing
    metrics.update(
        [{"spec": fresh, "rate_mbps": 7.9, "latency_p95_ms": 0.3, "ok": True}], {"fast": 50}, []
    )
    assert value("slice_ok", "metrics-fresh") == 1


def test_lost_pings_are_capped_for_the_graph():
    lossy = URLLC.model_copy(update={"name": "metrics-lossy"})
    row = {"spec": lossy, "rate_mbps": 2.0, "latency_p95_ms": float("inf"), "ok": False}
    metrics.update([row], {"fast": 50}, [])
    assert value("slice_latency_p95_ms", "metrics-lossy") == metrics.LOST_PING_MS


def test_starting_slices_are_not_judged_yet():
    new = URLLC.model_copy(update={"name": "metrics-starting"})
    row = {"spec": new, "rate_mbps": 0.0, "latency_p95_ms": 1000.0, "ok": False, "starting": True}
    metrics.update([row], {"fast": 50}, [])
    assert value("slice_ok", "metrics-starting") is None
