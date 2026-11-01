from slicing.evaluate import (
    CaseResult,
    baseline,
    check,
    classify_error,
    exit_code,
    load_cases,
    summarise,
)
from slicing.topology import load as load_topology

SPEC = {
    "src_ip": "10.0.0.1",
    "dst_ip": "10.0.0.2",
    "min_bandwidth_mbps": 10.0,
    "max_bandwidth_mbps": None,
    "max_latency_ms": 10.0,
    "path": "fast",
}
EXPECT = {
    "outcome": "deploy",
    "min_mbps": 10,
    "max_latency_ms": 10,
    "path": "fast",
    "hosts": ["h1", "h2"],
}


def test_case_file_is_consistent():
    cases = load_cases()
    topology = load_topology()
    assert len(cases) >= 20
    assert len({c["id"] for c in cases}) == len(cases)
    for case in cases:
        assert case["expect"]["outcome"] in ("deploy", "reject")
        baseline(case)  # deployed slices must be valid specs
        for host in case["expect"].get("hosts", []):
            assert host in topology.hosts
        if case["expect"].get("path"):
            assert case["expect"]["path"] in topology.paths


def test_exact_match_is_correct():
    assert check(EXPECT, deployed=True, spec=SPEC) == []


def test_each_kind_of_mistake_is_reported():
    assert check(EXPECT, True, {**SPEC, "min_bandwidth_mbps": 12}) == [
        "min 12 instead of 10 Mbit/s"
    ]
    assert "path slow instead of fast" in check(EXPECT, True, {**SPEC, "path": "slow"})
    assert any("max_latency_ms" in p for p in check(EXPECT, True, {**SPEC, "max_latency_ms": None}))
    assert any("hosts" in p for p in check(EXPECT, True, {**SPEC, "dst_ip": "10.0.0.6"}))
    assert check(EXPECT, False, SPEC) == ["not deployed, but should have been"]


def test_isolation_is_checked_when_the_case_asks_for_it():
    isolated = {"outcome": "deploy", "isolated": True}
    assert check(isolated, True, {**SPEC, "isolated": True}) == []
    assert check(isolated, True, {**SPEC, "isolated": False}) == ["isolated False instead of True"]


def test_ranges_and_tolerance():
    vague = {"outcome": "deploy", "min_mbps": [0.1, 5]}
    assert check(vague, True, {**SPEC, "min_bandwidth_mbps": 1}) == []
    assert check(vague, True, {**SPEC, "min_bandwidth_mbps": 25}) != []
    assert (
        check({"outcome": "deploy", "min_mbps": 10}, True, {**SPEC, "min_bandwidth_mbps": 10.1})
        == []
    )


def test_rejections():
    reject = {"outcome": "reject"}
    assert check(reject, deployed=False, spec=None) == []
    assert check(reject, deployed=True, spec=SPEC) == ["deployed, but should have been rejected"]


def test_outages_are_errors_not_correct_rejections():
    assert classify_error("refused: LLM unavailable, nothing changed: APITimeoutError") == "llm"
    assert classify_error("not measured, nothing changed: machine too busy") == "busy"
    assert classify_error("refused: 150 Mbit/s is above the link") is None


def test_summary_counts_per_mode_and_excludes_errors():
    def r(mode, correct, expected="deploy", deployed=True, attempts=1, error=None):
        return CaseResult(
            "c", "normal", mode, expected, deployed, correct, error, attempts=attempts
        )

    results = [
        r("with repair", True, attempts=2),
        r("with repair", True, expected="reject", deployed=False, attempts=0),
        r("no repair", False, attempts=1, deployed=False),
        r("no repair", False, error="llm"),
    ]
    with_repair, no_repair = summarise(results)
    assert (with_repair["correct"], with_repair["scored"], with_repair["repaired"]) == (2, 2, 1)
    assert (no_repair["correct"], no_repair["scored"], no_repair["errors"]) == (0, 1, 1)


def test_a_low_score_is_valid_but_an_incomplete_run_is_not():
    wrong = CaseResult("c", "normal", "no repair", "deploy", False, False, None)
    outage = CaseResult("c", "normal", "no repair", "deploy", False, False, "llm")
    assert exit_code([wrong]) == 0
    assert exit_code([wrong, outage]) == 1
