"""Intent -> slice spec: the LLM extracts targets from plain language.

The LLM only fills in a tool call (hosts, targets) or refuses. Code maps hosts
to IPs, assigns the queue, and validates everything with SliceSpec, so a
hallucinated host or a negative bandwidth never reaches the network.

    python -m slicing.intent "remote surgery from h1 to h2, under 10 ms"
"""

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError
from rich.console import Console

from slicing import llm
from slicing.config import LINK_MBPS
from slicing.spec import SliceFile, SliceSpec
from slicing.topology import load as load_topology

# Hosts a slice can use, from the topology file (the rest carry background traffic)
_TOPOLOGY = load_topology()
SLICE_HOSTS = {h: _TOPOLOGY.ip(h) for pair in _TOPOLOGY.slice_pairs for h in pair}
PAIRS = ", ".join(f"{a}->{b}" for a, b in _TOPOLOGY.slice_pairs)
HOST_OF_IP = {ip: h for h, ip in SLICE_HOSTS.items()}

SYSTEM_PROMPT = f"""You configure network slices on an SDN transport network.
Turn the user's request into exactly one tool call.

Network: slices enter at {_TOPOLOGY.ingress} and can take one of several paths, each its
own {LINK_MBPS:g} Mbit/s link (current state of each path is listed at the end).
Hosts available for slices: {", ".join(SLICE_HOSTS)}. Natural pairs are {PAIRS}.
Other hosts carry background traffic only.
Several slices can share a path. Each host pair carries at most one slice: if the user
does not name hosts, pick a pair that no deployed slice uses. If the user names a pair
that is already taken, refuse.

Slice types, for choosing sensible values when the request is vague:
- URLLC (remote surgery, industrial control): strict latency, small bandwidth (~5 Mbit/s).
- eMBB (video streaming): large guaranteed bandwidth (~25 Mbit/s for 4K), no strict latency.
- mMTC (IoT sensors): small aggregate bandwidth (~1 Mbit/s), no strict latency, isolated.

Rules:
- Set isolated to true when the user asks for isolation, and for mMTC unless the user says
  otherwise. An isolated slice's hosts can reach only each other, and cannot be shared with
  another slice: refuse if a host is already used by one. Otherwise leave isolated out.
- Use create_slice when the request can be met on this network.
- Use refuse when it cannot: unknown hosts, bandwidth above the link capacity,
  contradictory targets, or not a slicing request. Explain why in one sentence.
- Never invent targets the user stated differently. Convert units (Gbps, kbps, s) yourself.
- If a stated target is unusual for the slice type (for example tens of Mbit/s for IoT
  sensors, which normally send little data to save energy), still implement it as asked,
  but warn about it in the explanation and say what would be typical.
- In explanation, tell the user plainly what you configured, which values you assumed
  because the request did not state them, and anything in the request you did not
  implement. Do not claim the slice is verified: it is measured after you answer.
- "max", "cap", "limit", "at most" refer to max_bandwidth_mbps; "guaranteed", "at least"
  and plain bandwidth figures refer to min_bandwidth_mbps. If only a maximum is given,
  set the minimum to the slice type's typical value, but at most half the maximum,
  so the slice has a range to work in. Never set minimum and maximum equal unless the
  user explicitly asks for an exact rate.
- Choose a path for every slice. A path's round trip is pure propagation delay;
  queueing under load adds more. With a latency target, pick a path whose round trip
  is at most half the target. Without a latency target, prefer the path with the longer
  round trip if it has room: that keeps low-latency capacity free for slices that need
  it. Never pick a path without enough unguaranteed capacity for the slice's minimum.
  If the user names a path, use it. Say in the explanation which path and why.
- Bandwidths are data rates. Do not add anything for protocol headers: the system
  converts data rates to wire rates itself.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_slice",
            "description": "Create a network slice between two hosts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slice_type": {"type": "string", "enum": ["URLLC", "eMBB", "mMTC"]},
                    "src_host": {"type": "string", "enum": list(SLICE_HOSTS)},
                    "dst_host": {"type": "string", "enum": list(SLICE_HOSTS)},
                    "min_bandwidth_mbps": {"type": "number", "description": "guaranteed floor"},
                    "max_bandwidth_mbps": {
                        "type": "number",
                        "description": "cap; leave out if the request sets no maximum",
                    },
                    "max_latency_ms": {
                        "type": "number",
                        "description": "leave out if the request has no latency target",
                    },
                    "path": {
                        "type": "string",
                        "enum": list(_TOPOLOGY.paths),
                        "description": "which path the slice takes",
                    },
                    "isolated": {
                        "type": "boolean",
                        "description": "block all traffic between its hosts and any other host",
                    },
                    "explanation": {
                        "type": "string",
                        "description": "2-3 sentences for the user: what you set up, what you "
                        "assumed, what you did not implement",
                    },
                },
                "required": [
                    "slice_type",
                    "src_host",
                    "dst_host",
                    "min_bandwidth_mbps",
                    "path",
                    "explanation",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "refuse",
            "description": "Refuse a request that cannot or should not be implemented.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
]


@dataclass
class Refusal:
    reason: str


def slice_name(slice_type: str, src_host: str, dst_host: str) -> str:
    """Predictable names (e.g. urllc-h1-h2), so commands and scripts can rely on them.
    Unique because each host pair carries at most one slice."""
    return f"{slice_type.lower()}-{src_host}-{dst_host}"


def _known_path(path: str | None) -> str | None:
    if path is not None and path not in _TOPOLOGY.paths:
        raise KeyError(f"path {path}")
    return path


def describe_paths(guaranteed: dict[str, float] | None = None) -> str:
    """Each path's round trip and free capacity. guaranteed: wire Mbit/s already
    promised to deployed slices, per path."""
    guaranteed = guaranteed or {}
    lines = ["Paths (round trip = propagation only; free = not yet guaranteed to a slice):"]
    for name in _TOPOLOGY.paths:
        free = LINK_MBPS - guaranteed.get(name, 0)
        lines.append(
            f"- {name}: round trip {_TOPOLOGY.rtt_ms(name):g} ms,"
            f" {free:.0f} of {LINK_MBPS:g} Mbit/s free"
        )
    return "\n".join(lines)


def to_spec(tool_name: str, args: dict, queue_id: int = 1) -> SliceSpec | Refusal:
    """Turn the LLM's tool call into a validated spec (or a refusal)."""
    if tool_name == "refuse":
        return Refusal(args.get("reason", "no reason given"))
    if tool_name != "create_slice":
        return Refusal(f"model called an unknown tool: {tool_name}")
    try:
        return SliceSpec(
            name=slice_name(args["slice_type"], args["src_host"], args["dst_host"]),
            src_ip=SLICE_HOSTS[args["src_host"]],
            dst_ip=SLICE_HOSTS[args["dst_host"]],
            queue_id=queue_id,
            min_bandwidth_mbps=args["min_bandwidth_mbps"],
            max_bandwidth_mbps=args.get("max_bandwidth_mbps"),
            max_latency_ms=args.get("max_latency_ms"),
            path=_known_path(args.get("path")),
            isolated=args.get("isolated", False),
        )
    except KeyError as e:
        return Refusal(f"model used an unknown host or left out a field: {e}")
    except ValidationError as e:
        err = e.errors()[0]
        return Refusal(f"model produced an invalid spec: {err['msg']} (got {err['input']!r})")


def describe_deployed(deployed: list[SliceSpec]) -> str:
    if not deployed:
        return "No slices are deployed yet."
    lines = ["Slices already deployed (their host pairs are taken):"]
    for s in deployed:
        cap = f", max {s.max_bandwidth_mbps:g}" if s.max_bandwidth_mbps else ""
        path = s.path or _TOPOLOGY.default_path
        isolated = ", isolated" if s.isolated else ""
        lines.append(
            f"- {s.name}: {HOST_OF_IP.get(str(s.src_ip))} -> {HOST_OF_IP.get(str(s.dst_ip))},"
            f" min {s.min_bandwidth_mbps:g} Mbit/s{cap}, {path} path{isolated}"
        )
    return "\n".join(lines)


def parse_intent(
    intent: str,
    deployed: list[SliceSpec] = (),
    queue_id: int = 1,
    guaranteed: dict[str, float] | None = None,
) -> tuple[SliceSpec | Refusal, str]:
    """Returns the spec (or refusal) and the model's own explanation of what it did.
    guaranteed: wire Mbit/s already promised per path, for choosing a path."""
    context = "\n".join([SYSTEM_PROMPT, describe_deployed(deployed), describe_paths(guaranteed)])
    response = llm.client().chat.completions.create(
        model=llm.model(),
        messages=[
            {"role": "system", "content": context},
            {"role": "user", "content": intent},
        ],
        tools=TOOLS,
        tool_choice="required",
        temperature=0,
    )
    calls = response.choices[0].message.tool_calls
    if not calls:
        return Refusal("model did not call a tool"), ""
    call = calls[0].function
    args = json.loads(call.arguments)
    return to_spec(call.name, args, queue_id), args.get("explanation", "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turn a slicing intent into a slice spec")
    parser.add_argument("intent")
    parser.add_argument("--out", type=Path, help="write the slice file here")
    args = parser.parse_args(argv)

    load_dotenv()
    console = Console()
    result, explanation = parse_intent(args.intent)

    if isinstance(result, Refusal):
        console.print(f"[yellow]REFUSED:[/] {result.reason}")
        return 1

    console.print(f"[bold cyan]AI:[/] {explanation}\n")
    slice_file = SliceFile(slices=[result])
    console.print_json(slice_file.model_dump_json())
    if args.out:
        args.out.write_text(slice_file.model_dump_json(indent=2) + "\n")
        console.print(f"written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
