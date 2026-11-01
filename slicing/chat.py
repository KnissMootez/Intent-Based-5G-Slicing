"""Talk to the slicing system: a conversational agent with tools.

The chat model never touches the network itself. It calls tools, and the tools
keep every safety rule: deploy_slice runs the full pipeline (intent -> test copy
-> repair -> deploy, slicing.agent), and remove_slice asks *you* to confirm, in
code, before anything is removed.

    make chat
"""

import json
import sys
import time
from dataclasses import asdict

import openai
from dotenv import load_dotenv
from rich.console import Console

from slicing import agent, llm
from slicing.config import LINK_MBPS
from slicing.intent import HOST_OF_IP, PAIRS
from slicing.live import STATUS_FILE

MAX_TOOL_ROUNDS = 6  # tool calls the model may chain before it has to answer
STATUS_MAX_AGE_S = 10  # older live-status.json means the live network is not running

console = Console()

SYSTEM_PROMPT = f"""You are the operator assistant of a 5G-style network slicing system.
Slices are emulated on an SDN transport network: one {LINK_MBPS:g} Mbit/s bottleneck link,
slice host pairs {PAIRS}. You act only through tools.

- Creating a slice: call deploy_slice with a complete, self-contained request in plain
  language. Resolve references from the conversation ("it", "the video one") and include
  every target the user gave. The tool verifies the slice by measurement before deploying
  it. Report what it returns, with the measured numbers.
- Every slice runs on a path (list_slices shows which). To move one, use change_slice
  with a request that names the new path.
- Changing a slice: call change_slice with its name and a complete request for the new
  version. Never remove and redeploy instead: change_slice keeps the old version running
  until the new one passes verification, so a failed change loses nothing.
- Removing: call remove_slice. The tool asks the user to confirm; do not ask yourself.
- Questions about the current state: live_status for live measurements, list_slices for
  what is deployed. A slice with "starting": true was applied less than 20 s ago: its
  numbers are not settled yet, so say it is starting up, not that it is failing.
  The network is emulated on a laptop: latency has occasional spikes from CPU load.
- When reporting a slice, quote the user's targets ("targets" in tool results) and the
  measured values. Queue rates ("queue", min_mbps/max_mbps) are internal wire settings
  with header overhead added: never present them as the slice's guarantee.
- Never say something was deployed, removed or measured unless a tool result says so.
- If a tool refuses or fails, explain why in plain words and suggest what would work.
- If a result says the machine is too busy to measure, nothing was changed: tell the user
  to close other heavy programs and try again. Do not change the request.
- Keep answers short: two or three sentences with the key numbers.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_slices",
            "description": "List the deployed slices with their targets and hosts.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "live_status",
            "description": "Current measurements of every slice on the live network.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "deploy_slice",
            "description": "Create a slice from a plain-language request. Verifies it by "
            "measurement together with every deployed slice, repairs it if needed, and "
            "deploys it only if all targets are met. Takes about 30-90 seconds.",
            "parameters": {
                "type": "object",
                "properties": {
                    "request": {
                        "type": "string",
                        "description": "complete request, e.g. 'remote surgery from h1 to h2, "
                        "under 10 ms latency, 10 Mbps'",
                    }
                },
                "required": ["request"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "change_slice",
            "description": "Change a deployed slice, make-before-break: the new version is "
            "verified in place of the old one, and the old one keeps running unless the new "
            "version passes. Takes about 30-90 seconds.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "the deployed slice to change"},
                    "request": {
                        "type": "string",
                        "description": "complete request for the new version, including the "
                        "targets that stay the same",
                    },
                },
                "required": ["name", "request"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_slice",
            "description": "Remove a deployed slice by name. The user is asked to confirm.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
]


def ask_user(question: str) -> bool:
    return console.input(f"[bold yellow]{question} [y/N][/] ").strip().lower() in ("y", "yes")


# --------------------------------------------------------------------- tools


def list_slices() -> dict:
    deployed = agent.load_deployed()
    return {
        "slices": [
            {
                "name": s.name,
                "from": HOST_OF_IP.get(str(s.src_ip)),
                "to": HOST_OF_IP.get(str(s.dst_ip)),
                "min_bandwidth_mbps": s.min_bandwidth_mbps,
                "max_bandwidth_mbps": s.max_bandwidth_mbps,
                "max_latency_ms": s.max_latency_ms,
                "path": s.path or agent.topo.load().default_path,
                "isolated": s.isolated,
            }
            for s in deployed.slices
        ]
    }


def live_status(now: float | None = None) -> dict:
    if not STATUS_FILE.exists():
        return {"error": "the live network is not running (start it with `make live`)"}
    status = json.loads(STATUS_FILE.read_text())
    age = (now or time.time()) - status["time"]
    if age > STATUS_MAX_AGE_S:
        return {"error": f"the live network is not running (last update {age:.0f} s ago)"}
    return status


def remove(name: str, confirm=ask_user) -> dict:
    if name not in {s.name for s in agent.load_deployed().slices}:
        return {"removed": False, "reason": f"no deployed slice named {name}"}
    if not confirm(f"Remove slice {name}?"):
        return {"removed": False, "reason": "the user did not confirm"}
    agent.remove_slice(name)
    return {"removed": True, "slice": name}


class ChatAgent:
    """Hand-written tool loop: model -> tool calls -> results -> model, until it answers."""

    def __init__(self, duration: int = 10, confirm=ask_user):
        self.duration = duration
        self.confirm = confirm
        self.messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    def run_tool(self, name: str, args: dict) -> dict:
        if name == "list_slices":
            return list_slices()
        if name == "live_status":
            return live_status()
        if name == "deploy_slice":
            return asdict(agent.run_agent(args["request"], self.duration))
        if name == "change_slice":
            return asdict(agent.run_agent(args["request"], self.duration, replaces=args["name"]))
        if name == "remove_slice":
            return remove(args["name"], self.confirm)
        return {"error": f"unknown tool {name}"}

    def turn(self, user_text: str) -> str:
        self.messages.append({"role": "user", "content": user_text})
        for _ in range(MAX_TOOL_ROUNDS):
            message = (
                llm.client()
                .chat.completions.create(
                    model=llm.model(), messages=self.messages, tools=TOOLS, temperature=0
                )
                .choices[0]
                .message
            )
            calls = message.tool_calls or []
            self.messages.append(
                {
                    "role": "assistant",
                    "content": message.content or "",
                    **({"tool_calls": [c.model_dump() for c in calls]} if calls else {}),
                }
            )
            if not calls:
                return message.content or ""
            for call in calls:
                args = json.loads(call.function.arguments or "{}")
                console.print(f"[dim]→ {call.function.name}({json.dumps(args)})[/]")
                result = self.run_tool(call.function.name, args)
                self.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": json.dumps(result, default=str),
                    }
                )
        return "(stopped: too many tool calls in one turn)"


def main() -> int:
    if agent.needs_root():
        sys.exit("needs root (deploying runs Mininet): use `make chat`")
    load_dotenv(agent.ROOT / ".env")
    chat = ChatAgent()
    console.print(
        "[bold]Slicing assistant.[/] Ask for slices, changes, removals or status."
        " [dim]exit or Ctrl+D to quit[/]"
    )
    while True:
        try:
            text = console.input("\n[bold green]you >[/] ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if text.lower() in ("exit", "quit"):
            return 0
        if not text:
            continue
        before = len(chat.messages)
        try:
            console.print(f"[bold cyan]agent >[/] {chat.turn(text)}")
        except openai.APIError as e:
            del chat.messages[before:]  # forget the unfinished turn; the user can retry
            console.print(f"[red]LLM unavailable ({agent.llm_error(e)}), try again[/]")


if __name__ == "__main__":
    sys.exit(main())
