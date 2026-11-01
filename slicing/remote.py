"""Client of the network container's verification API (slicing.netapi).

Same inputs and results as verify.run, so the agent does not care where the test
copy runs.
"""

import json
import os
from pathlib import Path

import httpx

from slicing.spec import QueueConfig, SliceFile, SliceSpec
from slicing.verify import MachineBusy, Result


def parse_result(body: str, slices: list[SliceSpec]) -> tuple[list[Result], dict[str, float]]:
    data = json.loads(body)
    if data.get("busy"):
        raise MachineBusy(data["busy"])
    specs = {s.name: s for s in slices}
    results = [
        Result(specs[r["name"]], r["measured_mbps"], r["latency_ms"], r["isolation_leaks"])
        for r in data["results"]
    ]
    return results, data["flood_mbps"]


def run(
    slices_file: Path,  # unused: the file is sent as data, the same signature as verify.run
    slices: list[SliceSpec],
    duration: int,
    queues: dict[str, QueueConfig] | None = None,
) -> tuple[list[Result], dict[str, float]]:
    body = {
        "slice_file": SliceFile(slices=slices, queues=queues or {}).model_dump(mode="json"),
        "duration": duration,
    }
    # A run takes about a minute; the generous limit covers waiting for another one
    response = httpx.post(f"{os.environ['VERIFIER_URL']}/verify", json=body, timeout=600)
    response.raise_for_status()
    return parse_result(response.text, slices)
