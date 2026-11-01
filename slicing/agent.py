"""The agent: intent -> spec -> configure -> verify -> repair -> deploy.

The LLM extracts the targets once (slicing.intent); from then on they are
frozen. The new slice is always verified together with every slice already
deployed, so a change that breaks existing traffic is never deployed. After a
failed verification the LLM sees the measurements and may only tune the new
slice's queue rates, or give up. Deployed slices are frozen. Code validates
every proposal, and every attempt is appended to runs/agent-log.jsonl.

    make agent INTENT="remote surgery from h1 to h2, under 10 ms"
    make deployed          # list deployed slices
    make reset-slices      # start from an empty network
"""

import argparse
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import openai
from dotenv import load_dotenv
from pydantic import ValidationError
from rich.console import Console

from slicing import llm, remote, verify
from slicing import topology as topo
from slicing.config import LINK_MBPS, WIRE_OVERHEAD, default_queue, guaranteed_total
from slicing.intent import Refusal, parse_intent
from slicing.spec import QueueConfig, SliceFile, SliceSpec

ROOT = Path(__file__).resolve().parents[1]
DEPLOYED_FILE = ROOT / "slices" / "deployed.json"  # what is live on the network
CANDIDATE_FILE = ROOT / "slices" / "agent.json"  # deployed slices + the one being tried
LOG_FILE = ROOT / "runs" / "agent-log.jsonl"
# Controller of the live network
LIVE_API = os.environ.get("LIVE_API", "http://127.0.0.1:8080/slices")
MAX_ATTEMPTS = 3

console = Console()

REPAIR_PROMPT = f"""You repair a new network slice that failed verification.

The new slice's targets are fixed. You must never change them. You may change its queue
rates and the path it takes.
Other slices may already be deployed. They are frozen: you cannot change them, and the
new slice must not break them. Every attempt measures all slices together.

Queue rates are wire rates in Mbit/s, headers included. The first attempt used the
targets times {WIRE_OVERHEAD:.4f} (TCP/IP/Ethernet header overhead).
- min_mbps is the guaranteed rate. Raise it when measured bandwidth is below the minimum target.
- max_mbps is the ceiling. Lower it when measured bandwidth is above the maximum target;
  raise it when the ceiling keeps the slice below its minimum target.
- Neither may exceed the link ({LINK_MBPS:g} Mbit/s), and min_mbps <= max_mbps. The guaranteed
  rates of all slices together must fit in the link.
- If an existing slice fails, the new slice is taking its capacity: lower the new slice's
  max_mbps so the existing slices get theirs back, as long as the new slice can still
  meet its own targets. If it cannot, give up.
- Latency comes from the path and from queueing. Each path's round trip from propagation
  alone is listed under "paths". If the latency target fails and the slice's path has a
  round trip close to or above the target, move it to a faster path (adjust_queue with
  path). A path's capacity is separate: check the slice still fits there.
- A slice alone in its queue is usually fast. This network is emulated on one machine, so
  latency also has random spikes from CPU load that no queue setting changes: if latency
  fails on a path whose round trip is well under the target, lowering or raising queue
  rates is not a fix. Keep the queue as it was (or move paths if one is clearly faster).
- Use the history of earlier attempts: estimate how measured data rate scales with the
  queue rate, and size the next step from that instead of guessing.
- Aim inside the target range with a safety margin, never exactly at its edge:
  measurements vary by a few percent between runs. With a minimum target only, aim
  about 4% above it. With both a minimum and a maximum, aim for the middle.
- Queue rates are applied in coarse steps, so a change of 1-2% may have no effect at
  all. If a change did not move the measurement, the step was too small: change the
  rate by at least 3% next time. An unchanged measurement is not evidence that the
  traffic source is limited.

Call adjust_queue with the new rates (and a new path if moving it) and a one-sentence
reason. Call give_up only when no queue setting or path can meet the targets without
breaking deployed slices, for example when
the queue already runs at the link rate and still delivers too little, and explain why
in one sentence.
"""

REPAIR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "adjust_queue",
            "description": "Try new queue rates for the new slice.",
            "parameters": {
                "type": "object",
                "properties": {
                    "min_mbps": {"type": "number"},
                    "max_mbps": {"type": "number"},
                    "path": {
                        "type": "string",
                        "enum": list(topo.load().paths),
                        "description": "move the slice to this path; leave out to keep it",
                    },
                    "reason": {"type": "string"},
                },
                "required": ["min_mbps", "max_mbps", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "give_up",
            "description": "Stop: the targets cannot be met without breaking deployed slices.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
]


@dataclass
class Adjust:
    queue: QueueConfig
    reason: str
    path: str | None = None  # move the slice to this path


@dataclass
class GiveUp:
    reason: str


# ---------------------------------------------------------------- deployed state


def load_deployed() -> SliceFile:
    if not DEPLOYED_FILE.exists():
        return SliceFile(slices=[])
    return SliceFile.model_validate_json(DEPLOYED_FILE.read_text())


def deployed_queues(deployed: SliceFile) -> dict[str, QueueConfig]:
    """Queue of every deployed slice (defaults for any that were never tuned)."""
    return {
        s.name: deployed.queues.get(s.name) or default_queue(s, LINK_MBPS) for s in deployed.slices
    }


def next_queue_id(deployed: SliceFile) -> int:
    return max((s.queue_id for s in deployed.slices), default=0) + 1


def unique_name(spec: SliceSpec, deployed: SliceFile) -> SliceSpec:
    taken = {s.name for s in deployed.slices}
    if spec.name not in taken:
        return spec
    return spec.model_copy(update={"name": f"{spec.name}-{spec.queue_id}"})


def capacity_problem(
    queues: dict[str, QueueConfig],
    paths: dict[str, str] | None = None,
    link_mbps: float = LINK_MBPS,
) -> str | None:
    """Guarantees must fit per path: each path is its own link. `paths` maps slice
    name -> path (missing = default path)."""
    paths = paths or {}
    by_path: dict[str, list[QueueConfig]] = {}
    for name, queue in queues.items():
        by_path.setdefault(paths.get(name, "default"), []).append(queue)
    for path, path_queues in by_path.items():
        total = guaranteed_total(path_queues)
        if total > link_mbps:
            where = "" if path == "default" else f" on the {path} path"
            return (
                f"guaranteed rates would total {total:.2f} Mbit/s on the wire{where}, more than"
                f" the {link_mbps:g} Mbit/s link"
            )
    return None


def guaranteed_by_path(deployed: SliceFile) -> dict[str, float]:
    """Wire Mbit/s already guaranteed to deployed slices, per path."""
    paths = paths_of(deployed.slices)
    totals: dict[str, float] = {}
    for name, queue in deployed_queues(deployed).items():
        totals[paths[name]] = totals.get(paths[name], 0) + queue.min_mbps
    return totals


def latency_precheck(spec: SliceSpec) -> str | None:
    """A latency target below the path's propagation round trip fails for sure."""
    if spec.max_latency_ms is None:
        return None
    topology = topo.load()
    path = spec.path or topology.default_path
    rtt = topology.rtt_ms(path)
    if rtt >= spec.max_latency_ms:
        return (
            f"the {path} path's round trip is {rtt:g} ms from propagation alone, at or above"
            f" the {spec.max_latency_ms:g} ms target"
        )
    return None


def paths_of(slices: list[SliceSpec]) -> dict[str, str]:
    default = topo.load().default_path
    return {s.name: s.path or default for s in slices}


# -------------------------------------------------------------------- repair


def to_decision(tool_name: str, args: dict, link_mbps: float = LINK_MBPS) -> Adjust | GiveUp:
    """Turn the LLM's repair tool call into a bounded queue config, or a stop."""
    if tool_name == "give_up":
        return GiveUp(args.get("reason", "no reason given"))
    if tool_name != "adjust_queue":
        return GiveUp(f"model called an unknown tool: {tool_name}")
    try:
        queue = QueueConfig(min_mbps=args["min_mbps"], max_mbps=args["max_mbps"])
    except (KeyError, ValidationError) as e:
        return GiveUp(f"model proposed an invalid queue: {e}")
    if queue.max_mbps > link_mbps:
        return GiveUp(f"model proposed {queue.max_mbps} Mbit/s, above the {link_mbps} link")
    path = args.get("path")
    if path is not None and path not in topo.load().paths:
        return GiveUp(f"model proposed an unknown path: {path}")
    return Adjust(queue, args.get("reason", ""), path)


def attempt_record(
    attempt: int, queue: QueueConfig, new: verify.Result, existing: list[verify.Result]
) -> dict:
    return {
        "attempt": attempt,
        "path": verify.slice_path(new.spec, topo.load()),
        "queue": queue.model_dump(),
        "measured_mbps": round(new.measured_mbps, 3),
        "latency_p95_ms": new.latency_ms,
        "bandwidth_ok": new.bandwidth_ok,
        "latency_ok": new.latency_ok,
        "isolation_leaks": new.isolation_leaks,
        "existing_slices": [
            {"name": r.spec.name, "measured_mbps": round(r.measured_mbps, 3), "ok": r.passed}
            for r in existing
        ],
    }


def repair_message(spec: SliceSpec, deployed: list[SliceSpec], history: list[dict]) -> str:
    targets = spec.model_dump(
        include={"min_bandwidth_mbps", "max_bandwidth_mbps", "max_latency_ms"}
    )
    frozen = [
        s.model_dump(include={"name", "min_bandwidth_mbps", "max_bandwidth_mbps"}) for s in deployed
    ]
    return json.dumps(
        {
            "new_slice_targets": targets,
            "deployed_slices": frozen,
            "link_mbps": LINK_MBPS,
            "paths": {
                name: {"round_trip_ms": topo.load().rtt_ms(name)} for name in topo.load().paths
            },
            "attempts": history,
        },
        indent=2,
    )


def ask_for_repair(spec: SliceSpec, deployed: list[SliceSpec], history: list[dict]):
    response = llm.client().chat.completions.create(
        model=llm.model(),
        messages=[
            {"role": "system", "content": REPAIR_PROMPT},
            {"role": "user", "content": repair_message(spec, deployed, history)},
        ],
        tools=REPAIR_TOOLS,
        tool_choice="required",
        temperature=0,
    )
    calls = response.choices[0].message.tool_calls
    if not calls:
        return GiveUp("model did not call a tool")
    return to_decision(calls[0].function.name, json.loads(calls[0].function.arguments))


def log(event: dict) -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
    event = {"time": datetime.now(UTC).isoformat(timespec="seconds"), **event}
    with LOG_FILE.open("a") as f:
        f.write(json.dumps(event, default=str) + "\n")


# ---------------------------------------------------------------------- loop


def llm_error(e: Exception) -> str:
    status = getattr(e, "status_code", None)
    return f"{type(e).__name__}" + (f" (HTTP {status})" if status else "")


@dataclass
class Outcome:
    """What happened to one request; the chat agent reads this to answer the user."""

    deployed: bool
    summary: str
    slice: str | None = None
    explanation: str = ""  # the intent model's own account of what it configured
    attempts: list[dict] = field(default_factory=list)  # queue rates in here are internal
    targets: dict | None = None  # what the user asked for: report these, not queue rates
    spec: dict | None = None  # the final spec (path may have changed during repair)


def refuse(intent: str, reason: str) -> Outcome:
    console.print(f"[yellow]REFUSED:[/] {reason}")
    log({"intent": intent, "outcome": "refused", "reason": reason})
    return Outcome(False, f"refused: {reason}")


def without(deployed: SliceFile, name: str) -> SliceFile:
    """The deployed set minus one slice (and its queue)."""
    return SliceFile(
        slices=[s for s in deployed.slices if s.name != name],
        queues={n: q for n, q in deployed.queues.items() if n != name},
    )


@contextmanager
def deployed_lock():
    """One change to the deployed set at a time, across the chat and the API."""
    with DEPLOYED_FILE.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_verification(slices_file, slices, duration, queues):
    """Measure here, or in the network container when the agent runs in its own."""
    if os.environ.get("VERIFIER_URL"):
        return remote.run(slices_file, slices, duration, queues)
    return verify.run(slices_file, slices, duration, queues)


def needs_root() -> bool:
    return not os.environ.get("VERIFIER_URL") and os.geteuid() != 0


def run_agent(intent: str, duration: int, replaces: str | None = None) -> Outcome:
    with deployed_lock():
        return _run_agent(intent, duration, replaces)


def _run_agent(intent: str, duration: int, replaces: str | None = None) -> Outcome:
    """Deploy a new slice, or with `replaces`, change an existing one make-before-break:
    the new version is verified in place of the old one, and the old one keeps running
    untouched unless the new version passes."""
    current = load_deployed()
    if replaces is not None and replaces not in {s.name for s in current.slices}:
        return refuse(intent, f"no deployed slice named {replaces}")
    deployed = without(current, replaces) if replaces else current  # the slices to keep
    try:
        spec, explanation = parse_intent(
            intent, deployed.slices, next_queue_id(deployed), guaranteed_by_path(deployed)
        )
    except openai.APIError as e:
        return refuse(intent, f"LLM unavailable, nothing changed: {llm_error(e)}")
    if isinstance(spec, Refusal):
        return refuse(intent, spec.reason)
    spec = unique_name(spec, deployed)
    frozen = deployed_queues(deployed)
    queue = default_queue(spec, LINK_MBPS)
    targets = spec.model_dump(
        include={"min_bandwidth_mbps", "max_bandwidth_mbps", "max_latency_ms", "isolated"}
    )

    # Physics first: if the floor cannot fit on the wire, no measurement is needed
    if (needed := spec.min_bandwidth_mbps * WIRE_OVERHEAD) > LINK_MBPS:
        return refuse(
            intent,
            f"{spec.min_bandwidth_mbps:g} Mbit/s of data needs {needed:.1f} Mbit/s on the wire"
            f" (headers included), more than the {LINK_MBPS:g} Mbit/s link; at most"
            f" {LINK_MBPS / WIRE_OVERHEAD:.1f} Mbit/s fits",
        )

    # Checked in code before measuring: no queue setting can make this work
    if problem := capacity_problem(
        {**frozen, spec.name: queue}, paths_of([*deployed.slices, spec])
    ):
        return refuse(intent, f"{spec.name} does not fit: {problem}")
    console.print(f"[bold cyan]AI:[/] {explanation}\n")

    history: list[dict] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        queues = {**frozen, spec.name: queue}
        try:
            candidate = SliceFile(slices=[*deployed.slices, spec], queues=queues)
        except ValidationError as e:
            return refuse(intent, f"conflicts with a deployed slice: {e.errors()[0]['msg']}")
        # a repair proposal can overcommit too
        if problem := capacity_problem(queues, paths_of(candidate.slices)):
            return refuse(intent, f"repair proposal does not fit: {problem}")

        path = spec.path or topo.load().default_path
        console.rule(
            f"attempt {attempt}/{MAX_ATTEMPTS} · {spec.name} on the {path} path: queue"
            f" {queue.min_mbps:.3f}-{queue.max_mbps:.3f} Mbit/s on the wire"
            f" · {len(deployed.slices)} deployed slice(s) re-verified"
        )
        if reason := latency_precheck(spec):
            # Known from the topology: measuring would only confirm the failure
            console.print(f"[yellow]not measured:[/] {reason}")
            history.append(
                {
                    "attempt": attempt,
                    "path": path,
                    "queue": queue.model_dump(),
                    "not_measured": reason,
                }
            )
            base = {"intent": intent, "spec": spec.model_dump(), **history[-1]}
            results = []
        else:
            CANDIDATE_FILE.write_text(candidate.model_dump_json(indent=2) + "\n")
            try:
                results, flood_mbps = run_verification(
                    CANDIDATE_FILE, candidate.slices, duration, queues
                )
            except verify.MachineBusy as e:
                # Not a slice problem: repairing would only chase noise
                console.print(f"[yellow]NOT MEASURED:[/] {e}")
                log({"intent": intent, "spec": spec.model_dump(), "outcome": "machine_busy"})
                return Outcome(
                    False,
                    f"not measured, nothing changed: {e}",
                    spec.name,
                    explanation,
                    history,
                    targets,
                    spec.model_dump(mode="json"),
                )
            verify.print_results(results, flood_mbps)
            new = next(r for r in results if r.spec.name == spec.name)
            existing = [r for r in results if r.spec.name != spec.name]
            history.append(attempt_record(attempt, queue, new, existing))
            base = {"intent": intent, "spec": spec.model_dump(), **history[-1]}

        if results and all(r.passed for r in results):
            DEPLOYED_FILE.write_text(candidate.model_dump_json(indent=2) + "\n")
            still_ok = f"; {len(existing)} existing slice(s) still meet their targets"
            summary = f"deployed {spec.name} on the {path} path after {attempt} attempt(s)" + (
                still_ok if existing else ""
            )
            console.print(f"[bold green]DEPLOYED[/] {summary[len('deployed ') :]}")
            if replaces:
                summary += f" (replaces {replaces})"
            log({**base, "outcome": "deployed", "replaces": replaces})
            live = confirm_live(spec.name)
            return Outcome(
                True,
                f"{summary}; {live}",
                spec.name,
                explanation,
                history,
                targets,
                spec.model_dump(mode="json"),
            )
        if results and (broken := [r.spec.name for r in existing if not r.passed]):
            console.print(f"[red]would break deployed slice(s):[/] {', '.join(broken)}")
        if leaks := [leak for r in results for leak in r.isolation_leaks]:
            # Flow rules are not something the repair loop tunes: this is a bug, stop here
            summary = f"not deployed, isolation leak: {', '.join(leaks)}"
            console.print(f"[red]NOT DEPLOYED[/]: {summary}")
            log({**base, "outcome": "isolation_leak"})
            return Outcome(
                False,
                summary,
                spec.name,
                explanation,
                history,
                targets,
                spec.model_dump(mode="json"),
            )
        if attempt == MAX_ATTEMPTS:
            log({**base, "outcome": "out_of_attempts"})
            break

        try:
            decision = ask_for_repair(spec, deployed.slices, history)
        except openai.APIError as e:
            decision = GiveUp(f"LLM unavailable during repair, nothing deployed: {llm_error(e)}")
        if isinstance(decision, GiveUp):
            console.print(f"[yellow]AI gave up:[/] {decision.reason}")
            log({**base, "outcome": "gave_up", "reason": decision.reason})
            summary = f"not deployed, gave up: {decision.reason}"
            return Outcome(
                False,
                summary,
                spec.name,
                explanation,
                history,
                targets,
                spec.model_dump(mode="json"),
            )
        console.print(f"[bold cyan]AI repair:[/] {decision.reason}")
        log({**base, "outcome": "repairing", "reason": decision.reason, "new_path": decision.path})
        queue = decision.queue
        if decision.path and decision.path != path:
            console.print(f"moving {spec.name} from the {path} path to the {decision.path} path")
            spec = spec.model_copy(update={"path": decision.path})

    console.print(f"[red]NOT DEPLOYED[/]: targets still missed after {MAX_ATTEMPTS} attempts")
    summary = f"not deployed: targets still missed after {MAX_ATTEMPTS} attempts"
    return Outcome(
        False, summary, spec.name, explanation, history, targets, spec.model_dump(mode="json")
    )


def print_deployed() -> None:
    deployed = load_deployed()
    if not deployed.slices:
        console.print("no slices deployed")
        return
    queues = deployed_queues(deployed)
    for s in deployed.slices:
        q = queues[s.name]
        cap = f"-{s.max_bandwidth_mbps:g}" if s.max_bandwidth_mbps else "+"
        lat = f", <= {s.max_latency_ms:g} ms" if s.max_latency_ms else ""
        isolated = ", isolated" if s.isolated else ""
        console.print(
            f"{s.name}: {s.src_ip} -> {s.dst_ip} via {s.path or topo.load().default_path},"
            f" {s.min_bandwidth_mbps:g}{cap} Mbit/s{lat}{isolated}"
            f" (queue {s.queue_id}: {q.min_mbps:.3f}-{q.max_mbps:.3f} on the wire)"
        )


def confirm_live(name: str, timeout: float = 15) -> str:
    """Wait for the live network (make live) to report the slice as active."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            active = httpx.get(LIVE_API, timeout=2).json()
        except httpx.HTTPError:
            message = "live network not running: `make live` will apply it on start"
            console.print(message)
            return message
        if any(s["name"] == name for s in active):
            console.print(f"[bold green]LIVE[/] {name} is active on the live network")
            return "active on the live network"
        time.sleep(1)
    message = f"live network has not picked up {name} yet"
    console.print(f"[yellow]{message}[/]")
    return message


def remove_slice(name: str) -> bool:
    with deployed_lock():
        return _remove_slice(name)


def _remove_slice(name: str) -> bool:
    deployed = load_deployed()
    if name not in {s.name for s in deployed.slices}:
        console.print(f"no deployed slice named {name}")
        return False
    DEPLOYED_FILE.write_text(without(deployed, name).model_dump_json(indent=2) + "\n")
    log({"outcome": "removed", "slice": name})
    console.print(f"removed {name}; the live network drops it within seconds")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Intent -> verified slice, with self-repair")
    parser.add_argument("intent", nargs="?")
    parser.add_argument("--duration", type=int, default=10, help="seconds per measurement")
    parser.add_argument("--list", action="store_true", help="show deployed slices")
    parser.add_argument("--remove", metavar="NAME", help="remove one deployed slice")
    parser.add_argument(
        "--replaces", metavar="NAME", help="change this deployed slice into the intent"
    )
    parser.add_argument("--reset", action="store_true", help="remove all deployed slices")
    args = parser.parse_args(argv)

    if args.list:
        print_deployed()
        return 0
    if args.remove:
        return 0 if remove_slice(args.remove) else 1
    if args.reset:
        DEPLOYED_FILE.unlink(missing_ok=True)
        console.print("all slices removed")
        return 0
    if not args.intent:
        parser.error("give an intent, or --list / --remove / --reset")
    if needs_root():
        sys.exit("needs root (Mininet): use `make agent INTENT=...`")
    load_dotenv(ROOT / ".env")
    return 0 if run_agent(args.intent, args.duration, args.replaces).deployed else 1


if __name__ == "__main__":
    sys.exit(main())
