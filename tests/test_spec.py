from pathlib import Path

import pytest
from pydantic import ValidationError

from slicing.spec import SliceFile, SliceSpec, load_slices

ROOT = Path(__file__).resolve().parents[1]

VALID = {
    "name": "embb-demo",
    "src_ip": "10.0.0.1",
    "dst_ip": "10.0.0.2",
    "queue_id": 1,
    "min_bandwidth_mbps": 7,
}


def test_stage1_slice_file_is_valid():
    slices = load_slices(ROOT / "slices" / "stage1.json")
    assert [s.name for s in slices] == ["embb-demo"]
    assert slices[0].min_bandwidth_mbps == 70


@pytest.mark.parametrize(
    "override",
    [
        {"src_ip": "10.0.0.300"},
        {"dst_ip": "10.0.0.1"},  # same as src
        {"min_bandwidth_mbps": 0},
        {"queue_id": 0},  # best-effort queue
        {"name": ""},
        {"max_bandwidth_mbps": 3},  # cap below the guaranteed floor
    ],
)
def test_invalid_slice_is_rejected(override):
    with pytest.raises(ValidationError):
        SliceSpec(**{**VALID, **override})


@pytest.mark.parametrize("field", ["name", "queue_id"])
def test_duplicate_slices_are_rejected(field):
    other = {**VALID, "name": "other", "queue_id": 2, field: VALID[field]}
    with pytest.raises(ValidationError, match=f"duplicate slice {field}"):
        SliceFile(slices=[VALID, other])


SHARES_A_HOST = {**VALID, "name": "other", "queue_id": 2, "dst_ip": "10.0.0.6"}


def test_an_isolated_slice_cannot_share_a_host():
    with pytest.raises(ValidationError, match="shares a host"):
        SliceFile(slices=[{**VALID, "isolated": True}, SHARES_A_HOST])


def test_slices_may_share_a_host_when_neither_is_isolated():
    assert len(SliceFile(slices=[VALID, SHARES_A_HOST]).slices) == 2
