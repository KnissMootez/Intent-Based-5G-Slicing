import json

import pytest
from pydantic import ValidationError

from slicing.agent import (
    Adjust,
    GiveUp,
    capacity_problem,
    next_queue_id,
    repair_message,
    to_decision,
    unique_name,
)
from slicing.config import LINK_MBPS
from slicing.intent import describe_deployed
from slicing.spec import QueueConfig, SliceFile, SliceSpec


def make_slice(**overrides):
    fields = {
        "name": "exact-1",
        "src_ip": "10.0.0.1",
        "dst_ip": "10.0.0.2",
        "queue_id": 1,
        "min_bandwidth_mbps": 1,
        "max_bandwidth_mbps": 1.05,
    }
    return SliceSpec(**{**fields, **overrides})


SPEC = make_slice()
VIDEO = make_slice(name="video", src_ip="10.0.0.5", dst_ip="10.0.0.6", queue_id=2)


def test_adjust_becomes_a_queue_config():
    d = to_decision("adjust_queue", {"min_mbps": 1.12, "max_mbps": 1.15, "reason": "too slow"})
    assert isinstance(d, Adjust)
    assert d.queue.min_mbps == 1.12
    assert d.reason == "too slow"


def test_give_up_passes_the_reason_through():
    assert to_decision("give_up", {"reason": "link too small"}) == GiveUp("link too small")


def test_proposals_outside_the_rules_stop_the_loop():
    above_link = to_decision(
        "adjust_queue", {"min_mbps": 9, "max_mbps": 12, "reason": ""}, link_mbps=10
    )
    inverted = to_decision("adjust_queue", {"min_mbps": 3, "max_mbps": 2, "reason": ""})
    missing = to_decision("adjust_queue", {"min_mbps": 3})
    for d in (above_link, inverted, missing):
        assert isinstance(d, GiveUp)


def test_repair_message_shows_targets_deployed_slices_and_every_attempt():
    history = [{"attempt": 1, "queue": {"min_mbps": 1.05, "max_mbps": 1.1}, "measured_mbps": 0.93}]
    msg = json.loads(repair_message(SPEC, [VIDEO], history))
    assert msg["new_slice_targets"] == {
        "min_bandwidth_mbps": 1,
        "max_bandwidth_mbps": 1.05,
        "max_latency_ms": None,
    }
    assert msg["deployed_slices"][0]["name"] == "video"
    assert msg["attempts"][0]["measured_mbps"] == 0.93
    assert msg["link_mbps"] == LINK_MBPS


def test_capacity_check_rejects_guarantees_above_the_link():
    fits = {"a": QueueConfig(min_mbps=6, max_mbps=10), "b": QueueConfig(min_mbps=3, max_mbps=4)}
    too_much = {**fits, "c": QueueConfig(min_mbps=2, max_mbps=2)}
    assert capacity_problem(fits, link_mbps=10) is None
    assert "11.00 Mbit/s" in capacity_problem(too_much, link_mbps=10)


def test_new_slices_get_the_next_free_queue():
    assert next_queue_id(SliceFile(slices=[])) == 1
    assert next_queue_id(SliceFile(slices=[SPEC, VIDEO])) == 3


def test_name_clash_with_a_deployed_slice_is_renamed():
    deployed = SliceFile(slices=[VIDEO])
    clash = make_slice(name="video", queue_id=2)
    assert unique_name(clash, deployed).name == "video-2"
    assert unique_name(SPEC, deployed).name == "exact-1"


def test_two_slices_on_the_same_host_pair_are_rejected():
    with pytest.raises(ValidationError, match="same host pair"):
        SliceFile(slices=[SPEC, make_slice(name="other", queue_id=2)])


def test_llm_is_told_which_host_pairs_are_taken():
    assert "No slices" in describe_deployed([])
    text = describe_deployed([VIDEO])
    assert "video: h5 -> h6" in text


def test_llm_errors_are_summarised_without_a_traceback():
    import httpx
    import openai

    from slicing.agent import llm_error

    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    response = httpx.Response(500, request=request)
    err = openai.InternalServerError("Failed to generate completions", response=response, body=None)
    assert llm_error(err) == "InternalServerError (HTTP 500)"
