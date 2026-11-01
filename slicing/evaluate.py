"""Evaluation: run every case in eval/cases.yaml with and without the repair loop,
and score each outcome against the answer written down before running.

Each case runs in its own temporary state (its own deployed.json), never touching
the real one or the live network. Both modes run back to back per case, so they see
the same machine conditions. Outcomes caused by an LLM outage or a busy machine are
counted as errors, never as a correct rejection.

    make eval                                  # full run, needs a quiet machine
    make eval ONLY=urllc-basic,too-big         # a few cases
"""

import argparse
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from slicing import agent
from slicing.spec import SliceFile, SliceSpec
from slicing.topology import load as load_topology

ROOT = Path(__file__).resolve().parents[1]
CASES_FILE = ROOT / "eval" / "cases.yaml"
RESULTS_DIR = ROOT / "results"
WORK_DIR = ROOT / "runs" / "eval"
MODES = {"with repair": 3, "no repair": 1}  # mode -> attempts allowed
MIN_TOLERANCE = 0.02
LLM_RETRIES = 2  # re-run a case hit by an API outage before counting it as an error

console = Console()


@dataclass
class CaseResult:
    case: str
    category: str
    mode: str
    expected: str
    deployed: bool
    correct: bool
    error: str | None  # "llm" or "busy": not the agent's decision, excluded from the score
    problems: list[str] = field(default_factory=list)
    attempts: int = 0
    broke_existing: bool = False
    path: str | None = None
    summary: str = ""
    seconds: float = 0.0


# ------------------------------------------------------------------ pure parts


def load_cases(path: Path = CASES_FILE) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]


def baseline(case: dict) -> SliceFile:
    """The slices already deployed when the case's request arrives."""
    topology = load_topology()
    slices = [
        SliceSpec(
            name=d["name"],
            src_ip=topology.ip(d["from"]),
            dst_ip=topology.ip(d["to"]),
            queue_id=i,
            min_bandwidth_mbps=d["min"],
            max_bandwidth_mbps=d.get("max"),
            max_latency_ms=d.get("latency"),
            path=d.get("path"),
            isolated=d.get("isolated", False),
        )
        for i, d in enumerate(case.get("deployed", []), start=1)
    ]
    return SliceFile(slices=slices)


def classify_error(summary: str) -> str | None:
    if "LLM unavailable" in summary:
        return "llm"
    if "not measured" in summary:
        return "busy"
    return None


def check(expect: dict, deployed: bool, spec: dict | None) -> list[str]:
    """Differences between what happened and the expected outcome; empty = correct."""
    if expect["outcome"] == "reject":
        return ["deployed, but should have been rejected"] if deployed else []
    problems = [] if deployed else ["not deployed, but should have been"]
    if spec is None:
        return problems + ["no slice spec was produced"]

    want_min = expect.get("min_mbps")
    got_min = spec["min_bandwidth_mbps"]
    if isinstance(want_min, list):
        if not want_min[0] <= got_min <= want_min[1]:
            problems.append(f"min {got_min:g} outside {want_min[0]:g}-{want_min[1]:g} Mbit/s")
    elif want_min is not None and abs(got_min - want_min) > want_min * MIN_TOLERANCE:
        problems.append(f"min {got_min:g} instead of {want_min:g} Mbit/s")

    for key, field_name in (
        ("max_mbps", "max_bandwidth_mbps"),
        ("max_latency_ms", "max_latency_ms"),
        ("isolated", "isolated"),
    ):
        if key in expect and spec.get(field_name) != expect[key]:
            problems.append(f"{field_name} {spec.get(field_name)} instead of {expect[key]}")

    topology = load_topology()
    path = spec.get("path") or topology.default_path
    if "path" in expect and path != expect["path"]:
        problems.append(f"path {path} instead of {expect['path']}")
    if "hosts" in expect:
        want = [topology.ip(h) for h in expect["hosts"]]
        if [spec["src_ip"], spec["dst_ip"]] != want:
            problems.append(
                f"hosts {spec['src_ip']}->{spec['dst_ip']} instead of {expect['hosts']}"
            )
    return problems


def summarise(results: list[CaseResult]) -> list[dict]:
    """One row per mode: the headline numbers."""
    rows = []
    for mode in MODES:
        mine = [r for r in results if r.mode == mode]
        scored = [r for r in mine if r.error is None]
        deployed = [r for r in scored if r.deployed]
        rows.append(
            {
                "mode": mode,
                "correct": sum(r.correct for r in scored),
                "scored": len(scored),
                "deploy_ok": sum(r.correct for r in scored if r.expected == "deploy"),
                "deploy_cases": sum(r.expected == "deploy" for r in scored),
                "reject_ok": sum(r.correct for r in scored if r.expected == "reject"),
                "reject_cases": sum(r.expected == "reject" for r in scored),
                "repaired": sum(r.attempts > 1 for r in deployed),
                "avg_attempts": (sum(r.attempts for r in deployed) / len(deployed))
                if deployed
                else 0,
                "broke_existing": sum(r.broke_existing for r in mine),
                "errors": len(mine) - len(scored),
            }
        )
    return rows


def exit_code(results: list[CaseResult]) -> int:
    """A low score is a valid result. Unscored cases are not: the number is incomplete."""
    return 1 if any(r.error for r in results) else 0


# --------------------------------------------------------------------- running


def run_case(case: dict, mode: str, duration: int) -> CaseResult:
    work = WORK_DIR / case["id"] / mode.replace(" ", "-")
    work.mkdir(parents=True, exist_ok=True)
    agent.MAX_ATTEMPTS = MODES[mode]
    agent.DEPLOYED_FILE = work / "deployed.json"
    agent.CANDIDATE_FILE = work / "candidate.json"
    agent.LOG_FILE = work / "agent-log.jsonl"
    agent.confirm_live = lambda name, timeout=0: "evaluation run: not applied to the live network"

    start = baseline(case)
    if start.slices:
        agent.DEPLOYED_FILE.write_text(start.model_dump_json(indent=2))
    else:
        agent.DEPLOYED_FILE.unlink(missing_ok=True)

    console.rule(f"[bold]{case['id']}[/] · {mode} · {case['intent']}")
    began = time.time()
    outcome = agent.run_agent(case["intent"], duration)
    error = classify_error(outcome.summary)
    problems = check(case["expect"], outcome.deployed, outcome.spec)
    final = outcome.attempts[-1] if outcome.attempts else {}
    return CaseResult(
        case=case["id"],
        category=case["category"],
        mode=mode,
        expected=case["expect"]["outcome"],
        deployed=outcome.deployed,
        correct=error is None and not problems,
        error=error,
        problems=problems,
        attempts=len(outcome.attempts),
        broke_existing=outcome.deployed
        and any(not s["ok"] for s in final.get("existing_slices", [])),
        path=(outcome.spec or {}).get("path"),
        summary=outcome.summary,
        seconds=round(time.time() - began, 1),
    )


def write_report(results: list[CaseResult], started: datetime) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = started.strftime("%Y%m%d-%H%M")
    (WORK_DIR / f"results-{stamp}.json").write_text(
        json.dumps([asdict(r) for r in results], indent=2) + "\n"
    )
    lines = [
        "# Evaluation results",
        "",
        f"Run {started:%Y-%m-%d %H:%M}, {len({r.case for r in results})} cases from"
        " `eval/cases.yaml`, each run with and without the repair loop.",
        "",
        "| mode | correct | deploy cases right | reject cases right | repaired | avg attempts"
        " | broke existing slices | errors (LLM / busy) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in summarise(results):
        lines.append(
            f"| {s['mode']} | **{s['correct']}/{s['scored']}**"
            f" | {s['deploy_ok']}/{s['deploy_cases']} | {s['reject_ok']}/{s['reject_cases']}"
            f" | {s['repaired']} | {s['avg_attempts']:.2f}"
            f" | {s['broke_existing']} | {s['errors']} |"
        )
    lines += [
        "",
        "| case | category | mode | result | attempts | path | notes |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        verdict = "error" if r.error else ("correct" if r.correct else "**wrong**")
        notes = r.error or "; ".join(r.problems) or r.summary[:90]
        lines.append(
            f"| {r.case} | {r.category} | {r.mode} | {verdict} | {r.attempts} | {r.path or '-'}"
            f" | {notes.replace('|', '/')} |"
        )
    report = RESULTS_DIR / "eval-latest.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def print_summary(results: list[CaseResult]) -> None:
    table = Table(title="Evaluation")
    for col in (
        "mode",
        "correct",
        "deploy right",
        "reject right",
        "repaired",
        "broke existing",
        "errors",
    ):
        table.add_column(col)
    for s in summarise(results):
        table.add_row(
            s["mode"],
            f"{s['correct']}/{s['scored']}",
            f"{s['deploy_ok']}/{s['deploy_cases']}",
            f"{s['reject_ok']}/{s['reject_cases']}",
            str(s["repaired"]),
            str(s["broke_existing"]),
            str(s["errors"]),
        )
    console.print(table)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score the agent on eval/cases.yaml")
    parser.add_argument("--only", help="comma-separated case ids")
    parser.add_argument("--duration", type=int, default=10, help="seconds per measurement")
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        sys.exit("needs root (Mininet): use `make eval`")
    load_dotenv(ROOT / ".env")
    cases = load_cases()
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]

    started = datetime.now()
    results = []
    for case in cases:
        for mode in MODES:
            result = run_case(case, mode, args.duration)
            for _ in range(LLM_RETRIES):  # an API outage says nothing about the agent
                if result.error != "llm":
                    break
                console.print("[yellow]LLM unavailable, running the case again[/]")
                result = run_case(case, mode, args.duration)
            results.append(result)
    print_summary(results)
    console.print(f"report: {write_report(results, started)}")
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
