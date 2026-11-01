import json

import pytest
from pydantic import ValidationError

from slicing.agent import (
    Adjust,
    GiveUp,
    capacity_problem,
    guaranteed_by_path,
    latency_precheck,
    next_queue_id,
    repair_message,
    to_decision,
    unique_name,
    without,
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


def test_without_drops_one_slice_and_its_queue():
    deployed = SliceFile(
        slices=[SPEC, VIDEO],
        queues={"video": QueueConfig(min_mbps=40, max_mbps=100)},
    )
    rest = without(deployed, "video")
    assert [s.name for s in rest.slices] == ["exact-1"]
    assert rest.queues == {}


def test_impossible_floor_is_refused_before_measuring(tmp_path, monkeypatch):
    import slicing.agent as agent_module

    deployed_file = tmp_path / "deployed.json"
    old = make_slice(
        name="embb-h5-h6", src_ip="10.0.0.5", dst_ip="10.0.0.6", max_bandwidth_mbps=None
    )
    deployed_file.write_text(SliceFile(slices=[old]).model_dump_json())
    monkeypatch.setattr(agent_module, "DEPLOYED_FILE", deployed_file)
    monkeypatch.setattr(agent_module, "LOG_FILE", tmp_path / "log.jsonl")
    greedy = old.model_copy(update={"min_bandwidth_mbps": LINK_MBPS * 0.99})
    monkeypatch.setattr(agent_module, "parse_intent", lambda *a, **k: (greedy, "explained"))

    def must_not_measure(*a, **k):
        raise AssertionError("verifier should not run")

    monkeypatch.setattr(agent_module.verify, "run", must_not_measure)

    outcome = agent_module.run_agent("video at 99", 10, replaces="embb-h5-h6")
    assert not outcome.deployed
    assert "on the wire" in outcome.summary
    assert SliceFile.model_validate_json(deployed_file.read_text()).slices == [old]  # untouched


def test_repair_can_move_a_slice_to_another_path():
    d = to_decision(
        "adjust_queue", {"min_mbps": 10.5, "max_mbps": 100, "path": "fast", "reason": "x"}
    )
    assert isinstance(d, Adjust) and d.path == "fast"
    stay = to_decision("adjust_queue", {"min_mbps": 10.5, "max_mbps": 100, "reason": "x"})
    assert stay.path is None
    assert isinstance(
        to_decision("adjust_queue", {"min_mbps": 1, "max_mbps": 2, "path": "scenic", "reason": ""}),
        GiveUp,
    )


def test_latency_target_below_the_paths_round_trip_fails_without_measuring():
    surgery = make_slice(max_latency_ms=10, max_bandwidth_mbps=None)
    assert "14 ms" in latency_precheck(surgery.model_copy(update={"path": "slow"}))
    assert latency_precheck(surgery.model_copy(update={"path": "fast"})) is None
    assert latency_precheck(make_slice(path="slow")) is None  # no latency target


def test_capacity_is_counted_per_path():
    video = make_slice(
        name="video",
        src_ip="10.0.0.5",
        dst_ip="10.0.0.6",
        queue_id=2,
        min_bandwidth_mbps=40,
        max_bandwidth_mbps=None,
        path="slow",
    )
    deployed = SliceFile(slices=[SPEC, video])
    totals = guaranteed_by_path(deployed)
    assert set(totals) == {"fast", "slow"}
    assert round(totals["slow"], 1) == 41.8


def test_busy_machine_means_no_repair_and_no_deploy(tmp_path, monkeypatch):
    import slicing.agent as agent_module

    deployed_file = tmp_path / "deployed.json"
    monkeypatch.setattr(agent_module, "DEPLOYED_FILE", deployed_file)
    monkeypatch.setattr(agent_module, "CANDIDATE_FILE", tmp_path / "candidate.json")
    monkeypatch.setattr(agent_module, "LOG_FILE", tmp_path / "log.jsonl")
    spec = make_slice(max_bandwidth_mbps=None, path="fast")
    monkeypatch.setattr(agent_module, "parse_intent", lambda *a, **k: (spec, "explained"))

    def busy(*a, **k):
        raise agent_module.verify.MachineBusy("machine too busy to measure reliably")

    def must_not_repair(*a, **k):
        raise AssertionError("repair must not run on a busy machine")

    monkeypatch.setattr(agent_module.verify, "run", busy)
    monkeypatch.setattr(agent_module, "ask_for_repair", must_not_repair)

    outcome = agent_module.run_agent("surgery", 10)
    assert not outcome.deployed
    assert "not measured" in outcome.summary
    assert not deployed_file.exists()


def test_isolation_leak_means_no_repair_and_no_deploy(tmp_path, monkeypatch):
    import slicing.agent as agent_module

    deployed_file = tmp_path / "deployed.json"
    monkeypatch.setattr(agent_module, "DEPLOYED_FILE", deployed_file)
    monkeypatch.setattr(agent_module, "CANDIDATE_FILE", tmp_path / "candidate.json")
    monkeypatch.setattr(agent_module, "LOG_FILE", tmp_path / "log.jsonl")
    spec = make_slice(max_bandwidth_mbps=None, path="fast", isolated=True)
    monkeypatch.setattr(agent_module, "parse_intent", lambda *a, **k: (spec, "explained"))

    def leaky(slices_file, slices, duration, queues):
        leak = agent_module.verify.Result(slices[0], 50.0, 2.0, ["10.0.0.3 -> 10.0.0.1"])
        return [leak], {}

    def must_not_repair(*a, **k):
        raise AssertionError("queue rates cannot fix a leak")

    monkeypatch.setattr(agent_module.verify, "run", leaky)
    monkeypatch.setattr(agent_module, "ask_for_repair", must_not_repair)

    outcome = agent_module.run_agent("surgery", 10)
    assert not outcome.deployed
    assert "isolation leak: 10.0.0.3 -> 10.0.0.1" in outcome.summary
    assert not deployed_file.exists()
