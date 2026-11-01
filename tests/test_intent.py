from slicing.intent import Refusal, describe_paths, to_spec
from slicing.spec import SliceSpec

SURGERY = {
    "slice_type": "URLLC",
    "src_host": "h1",
    "dst_host": "h2",
    "min_bandwidth_mbps": 1,
    "max_latency_ms": 10,
}


def test_create_slice_maps_hosts_to_ips():
    spec = to_spec("create_slice", SURGERY)
    assert isinstance(spec, SliceSpec)
    assert str(spec.src_ip) == "10.0.0.1"
    assert str(spec.dst_ip) == "10.0.0.2"
    assert spec.max_latency_ms == 10
    assert spec.queue_id == 1


def test_no_latency_target_stays_none():
    spec = to_spec("create_slice", {**SURGERY, "max_latency_ms": None})
    assert spec.max_latency_ms is None


def test_refuse_passes_the_reason_through():
    result = to_spec("refuse", {"reason": "link is only 10 Mbit/s"})
    assert result == Refusal("link is only 10 Mbit/s")


def test_hallucinated_host_becomes_a_refusal():
    result = to_spec("create_slice", {**SURGERY, "dst_host": "h9"})
    assert isinstance(result, Refusal)
    assert "h9" in result.reason


def test_invalid_values_become_a_refusal():
    assert isinstance(to_spec("create_slice", {**SURGERY, "min_bandwidth_mbps": -5}), Refusal)
    assert isinstance(to_spec("create_slice", {**SURGERY, "dst_host": "h1"}), Refusal)


def test_unknown_tool_becomes_a_refusal():
    assert isinstance(to_spec("delete_network", {}), Refusal)


def test_bandwidth_cap_is_passed_through():
    spec = to_spec("create_slice", {**SURGERY, "max_bandwidth_mbps": 2})
    assert spec.max_bandwidth_mbps == 2
    assert to_spec("create_slice", SURGERY).max_bandwidth_mbps is None


def test_names_are_built_by_code_not_the_model():
    spec = to_spec("create_slice", {**SURGERY, "name": "whatever-the-model-says"})
    assert spec.name == "urllc-h1-h2"


def test_path_is_passed_through_and_checked():
    assert to_spec("create_slice", {**SURGERY, "path": "fast"}).path == "fast"
    assert to_spec("create_slice", SURGERY).path is None  # default path
    unknown = to_spec("create_slice", {**SURGERY, "path": "scenic"})
    assert isinstance(unknown, Refusal)
    assert "scenic" in unknown.reason


def test_isolation_is_off_unless_the_model_sets_it():
    assert to_spec("create_slice", SURGERY).isolated is False
    assert to_spec("create_slice", {**SURGERY, "isolated": True}).isolated is True


def test_the_model_sees_each_paths_delay_and_free_capacity():
    text = describe_paths({"slow": 41.8})
    assert "fast: round trip 2 ms, 100 of 100 Mbit/s free" in text
    assert "slow: round trip 14 ms, 58 of 100 Mbit/s free" in text
