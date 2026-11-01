"""Slice specs: the structured form of an intent.

Two separate things live in a slice file:
- specs: the targets the user asked for, as data rates. Never changed by repair.
- queues: how the OVS queue is configured, as wire rates. The repair loop tunes
  these; when absent, they are derived from the targets (slicing.config).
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
    path: str | None = Field(default=None, description="named path; None = the default path")
    isolated: bool = Field(default=False, description="its hosts can reach only each other")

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


class QueueConfig(BaseModel):
    """OVS HTB queue rates in Mbit/s on the wire (headers included)."""

    min_mbps: float = Field(gt=0, description="guaranteed rate")
    max_mbps: float = Field(gt=0, description="ceiling")

    @model_validator(mode="after")
    def _ordered(self):
        if self.max_mbps < self.min_mbps:
            raise ValueError("queue max_mbps must be >= min_mbps")
        return self


class SliceFile(BaseModel):
    slices: list[SliceSpec]
    queues: dict[str, QueueConfig] = Field(default_factory=dict, description="by slice name")

    @model_validator(mode="after")
    def _unique(self):
        for field in ("name", "queue_id"):
            values = [getattr(s, field) for s in self.slices]
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate slice {field}")
        pairs = [(s.src_ip, s.dst_ip) for s in self.slices]
        if len(pairs) != len(set(pairs)):
            raise ValueError("two slices on the same host pair cannot be told apart")
        for s in self.slices:
            for other in self.slices:
                if (
                    s.isolated
                    and other is not s
                    and {s.src_ip, s.dst_ip} & {other.src_ip, other.dst_ip}
                ):
                    raise ValueError(f"isolated slice {s.name} shares a host with {other.name}")
        unknown = set(self.queues) - {s.name for s in self.slices}
        if unknown:
            raise ValueError(f"queue config for unknown slice: {sorted(unknown)}")
        return self


def load_slice_file(path: str | Path) -> SliceFile:
    return SliceFile.model_validate_json(Path(path).read_text())


def load_slices(path: str | Path) -> list[SliceSpec]:
    return load_slice_file(path).slices
