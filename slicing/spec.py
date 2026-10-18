"""Slice specs: the structured form of an intent.

The agent writes them, the controller applies them, the verifier checks them.
"""

from ipaddress import IPv4Address
from pathlib import Path

from pydantic import BaseModel, Field, model_validator


class SliceSpec(BaseModel):
    name: str = Field(min_length=1)
    src_ip: IPv4Address
    dst_ip: IPv4Address
    queue_id: int = Field(ge=1, description="OVS queue; 0 is reserved for best effort")
    min_bandwidth_mbps: float = Field(gt=0)
    max_bandwidth_mbps: float | None = Field(
        default=None, gt=0, description="cap; None = may borrow the whole link"
    )
    max_latency_ms: float | None = Field(default=None, gt=0, description="p95 round-trip time")

    @model_validator(mode="after")
    def _consistent(self):
        if self.src_ip == self.dst_ip:
            raise ValueError("src_ip and dst_ip must differ")
        if (
            self.max_bandwidth_mbps is not None
            and self.max_bandwidth_mbps < self.min_bandwidth_mbps
        ):
            raise ValueError("max_bandwidth_mbps must be >= min_bandwidth_mbps")
        return self


class SliceFile(BaseModel):
    slices: list[SliceSpec]

    @model_validator(mode="after")
    def _unique(self):
        for field in ("name", "queue_id"):
            values = [getattr(s, field) for s in self.slices]
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate slice {field}")
        return self


def load_slices(path: str | Path) -> list[SliceSpec]:
    return SliceFile.model_validate_json(Path(path).read_text()).slices
