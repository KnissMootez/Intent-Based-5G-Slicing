import pytest

from slicing.config import WIRE_OVERHEAD, wire_mbps


def test_data_rate_is_scaled_up_for_headers():
    assert wire_mbps(1, link_mbps=10) == pytest.approx(1.0456, abs=1e-4)


def test_measured_9_56_on_a_10_mbit_link_needs_the_whole_link():
    # Match 1: a 10 Mbit/s link delivered 9.56 Mbit/s of data
    assert wire_mbps(9.56, link_mbps=10) == pytest.approx(10, abs=0.01)


def test_wire_rate_never_exceeds_the_link():
    assert wire_mbps(9.8, link_mbps=10) == 10
    assert WIRE_OVERHEAD > 1


def test_traffic_model_paces_latency_slices_and_lets_others_be_greedy():
    from slicing.config import offered_load_mbps, traffic_command
    from slicing.spec import SliceSpec

    base = {"name": "s", "src_ip": "10.0.0.1", "dst_ip": "10.0.0.2", "queue_id": 1}
    urllc = SliceSpec(**base, min_bandwidth_mbps=10, max_latency_ms=10)
    video = SliceSpec(**base, min_bandwidth_mbps=40)

    assert offered_load_mbps(urllc) == 8
    assert traffic_command(urllc, "10.0.0.2", 5201)[-3:] == ["-u", "-b", "8M"]
    assert offered_load_mbps(video) is None
    assert "-u" not in traffic_command(video, "10.0.0.2", 5201)
