import json

from slicing.agent import Adjust, GiveUp, repair_message, to_decision
from slicing.spec import SliceSpec

SPEC = SliceSpec(
    name="exact-1",
    src_ip="10.0.0.1",
    dst_ip="10.0.0.2",
    queue_id=1,
    min_bandwidth_mbps=1,
    max_bandwidth_mbps=1.05,
)


def test_adjust_becomes_a_queue_config():
    d = to_decision("adjust_queue", {"min_mbps": 1.12, "max_mbps": 1.15, "reason": "too slow"})
    assert isinstance(d, Adjust)
    assert d.queue.min_mbps == 1.12
    assert d.reason == "too slow"


def test_give_up_passes_the_reason_through():
    assert to_decision("give_up", {"reason": "link too small"}) == GiveUp("link too small")


def test_proposals_outside_the_rules_stop_the_loop():
    above_link = to_decision("adjust_queue", {"min_mbps": 9, "max_mbps": 12, "reason": ""})
    inverted = to_decision("adjust_queue", {"min_mbps": 3, "max_mbps": 2, "reason": ""})
    missing = to_decision("adjust_queue", {"min_mbps": 3})
    for d in (above_link, inverted, missing):
        assert isinstance(d, GiveUp)


def test_repair_message_shows_targets_and_every_attempt():
    history = [{"attempt": 1, "queue": {"min_mbps": 1.05, "max_mbps": 1.1}, "measured_mbps": 0.93}]
    msg = json.loads(repair_message(SPEC, history))
    assert msg["targets"] == {
        "min_bandwidth_mbps": 1,
        "max_bandwidth_mbps": 1.05,
        "max_latency_ms": None,
    }
    assert msg["attempts"][0]["measured_mbps"] == 0.93
    assert msg["link_mbps"] == 10
