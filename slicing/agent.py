"""The agent: intent -> spec -> configure -> verify -> repair.

The LLM extracts the targets once (slicing.intent); from then on they are
frozen. After a failed verification the LLM sees the measurements and may only
tune the queue rates, or give up. Code validates every proposal, and every
attempt is appended to runs/agent-log.jsonl.

    make agent INTENT="remote surgery from h1 to h2, under 10 ms"
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError
from rich.console import Console

from slicing import llm, verify
from slicing.config import WIRE_OVERHEAD, default_queue
from slicing.intent import Refusal, parse_intent
from slicing.spec import QueueConfig, SliceFile, SliceSpec

ROOT = Path(__file__).resolve().parents[1]
SLICE_FILE = ROOT / "slices" / "agent.json"
LOG_FILE = ROOT / "runs" / "agent-log.jsonl"
MAX_ATTEMPTS = 3
LINK_MBPS = verify.LINK_MBPS

console = Console()

REPAIR_PROMPT = f"""You tune the OVS HTB queue of a network slice that failed verification.

The slice's targets are fixed. You must never change them, only the queue rates.
Queue rates are wire rates in Mbit/s, headers included. The first attempt used the
targets times {WIRE_OVERHEAD:.4f} (TCP/IP/Ethernet header overhead).
- min_mbps is the guaranteed rate. Raise it when measured bandwidth is below the minimum target.
- max_mbps is the ceiling. Lower it when measured bandwidth is above the maximum target;
  raise it when the ceiling keeps the slice below its minimum target.
- Neither may exceed the link ({LINK_MBPS} Mbit/s), and min_mbps <= max_mbps.
- Latency comes from queueing, not from rates: a slice alone in its queue is usually fast.
- Use the history of earlier attempts: estimate how measured data rate scales with the
  queue rate, and size the next step from that instead of guessing.
- Aim inside the target range with a safety margin, never exactly at its edge:
  measurements vary by a few percent between runs. With a minimum target only, aim
  about 4% above it. With both a minimum and a maximum, aim for the middle.
- Queue rates are applied in coarse steps, so a change of 1-2% may have no effect at
  all. If a change did not move the measurement, the step was too small: change the
  rate by at least 3% next time. An unchanged measurement is not evidence that the
  traffic source is limited.

Call adjust_queue with the new rates and a one-sentence reason. Call give_up only when
no queue setting can meet the targets on this link, for example when the queue already
runs at the link rate and still delivers too little, and explain why in one sentence.
"""

REPAIR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "adjust_queue",
            "description": "Try new queue rates for the slice.",
            "parameters": {
                "type": "object",
                "properties": {
                    "min_mbps": {"type": "number"},
                    "max_mbps": {"type": "number"},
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
            "description": "Stop: the targets cannot be met on this network.",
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


@dataclass
class GiveUp:
    reason: str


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
    return Adjust(queue, args.get("reason", ""))


def attempt_record(attempt: int, queue: QueueConfig, result: verify.Result) -> dict:
    return {
        "attempt": attempt,
        "queue": queue.model_dump(),
        "measured_mbps": round(result.measured_mbps, 3),
        "latency_p95_ms": result.latency_ms,
        "bandwidth_ok": result.bandwidth_ok,
        "latency_ok": result.latency_ok,
    }


def repair_message(spec: SliceSpec, history: list[dict]) -> str:
    targets = spec.model_dump(
        include={"min_bandwidth_mbps", "max_bandwidth_mbps", "max_latency_ms"}
    )
    return json.dumps({"targets": targets, "link_mbps": LINK_MBPS, "attempts": history}, indent=2)


def ask_for_repair(spec: SliceSpec, history: list[dict]) -> Adjust | GiveUp:
    response = llm.client().chat.completions.create(
        model=llm.model(),
        messages=[
            {"role": "system", "content": REPAIR_PROMPT},
            {"role": "user", "content": repair_message(spec, history)},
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


def run_agent(intent: str, duration: int) -> bool:
    spec, explanation = parse_intent(intent)
    if isinstance(spec, Refusal):
        console.print(f"[yellow]REFUSED:[/] {spec.reason}")
        log({"intent": intent, "outcome": "refused", "reason": spec.reason})
        return False
    console.print(f"[bold cyan]AI:[/] {explanation}\n")

    queue = default_queue(spec, LINK_MBPS)
    history: list[dict] = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        console.rule(
            f"attempt {attempt}/{MAX_ATTEMPTS} · queue {queue.min_mbps:.3f}-{queue.max_mbps:.3f}"
            " Mbit/s on the wire"
        )
        SLICE_FILE.write_text(
            SliceFile(slices=[spec], queues={spec.name: queue}).model_dump_json(indent=2) + "\n"
        )
        results, flood_mbps = verify.run(SLICE_FILE, [spec], duration, {spec.name: queue})
        verify.print_results(results, flood_mbps)
        history.append(attempt_record(attempt, queue, results[0]))
        base = {"intent": intent, "spec": spec.model_dump(), **history[-1]}

        if results[0].passed:
            console.print(f"[bold green]DEPLOYABLE[/] after {attempt} attempt(s): {SLICE_FILE}")
            log({**base, "outcome": "passed"})
            return True
        if attempt == MAX_ATTEMPTS:
            log({**base, "outcome": "out_of_attempts"})
            break

        decision = ask_for_repair(spec, history)
        if isinstance(decision, GiveUp):
            console.print(f"[yellow]AI gave up:[/] {decision.reason}")
            log({**base, "outcome": "gave_up", "reason": decision.reason})
            return False
        console.print(f"[bold cyan]AI repair:[/] {decision.reason}")
        log({**base, "outcome": "repairing", "reason": decision.reason})
        queue = decision.queue

    console.print(f"[red]NOT DEPLOYED[/]: targets still missed after {MAX_ATTEMPTS} attempts")
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Intent -> verified slice, with self-repair")
    parser.add_argument("intent")
    parser.add_argument("--duration", type=int, default=10, help="seconds per measurement")
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make agent INTENT=...`")
    load_dotenv(ROOT / ".env")
    return 0 if run_agent(args.intent, args.duration) else 1


if __name__ == "__main__":
    sys.exit(main())
