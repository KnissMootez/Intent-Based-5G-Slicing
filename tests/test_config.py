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
