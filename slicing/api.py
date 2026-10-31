"""Public API of the agent.

    POST   /slices          {"request": "...", "replaces": "name"?}  takes 30-90 s
    GET    /slices          what is deployed
    DELETE /slices/{name}   remove one; calling it is the confirmation
    GET    /status          live measurements
    GET    /health
    GET    /                the web chat page
    POST   /chat            {"message": "..."}, streams one JSON object per line
    POST   /chat/confirm    {"yes": true|false}, answers a pending removal question

Compose publishes it on 127.0.0.1 only: there is no login, and it changes the network.
"""

import json
import math
import queue
import threading
from dataclasses import asdict
from pathlib import Path

import openai
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from slicing import agent, chat, verify

DURATION_S = 10
CONFIRM_TIMEOUT_S = 120  # no answer counts as no
PROGRESS_WIDTH = 100
PAGE = Path(__file__).parent / "web" / "index.html"

load_dotenv(agent.ROOT / ".env")

app = FastAPI(title="Intent-based slicing")


class SliceRequest(BaseModel):
    request: str = Field(min_length=1, description="what you want, in plain language")
    replaces: str | None = Field(default=None, description="deployed slice to change")


class ChatMessage(BaseModel):
    message: str = Field(min_length=1)


class ConfirmAnswer(BaseModel):
    yes: bool


class WebChat:
    """One conversation, one turn at a time: this is a single-user tool on localhost."""

    def __init__(self):
        self.busy = threading.Lock()
        self.events: queue.Queue = queue.Queue()
        self.answers: queue.Queue = queue.Queue()
        self.waiting = False
        self.agent = chat.ChatAgent(DURATION_S, self.confirm)

    def confirm(self, question: str) -> bool:
        """The removal tool blocks here until the person answers; silence means no."""
        while not self.answers.empty():
            self.answers.get_nowait()  # a stale click must not answer this question
        self.waiting = True
        self.events.put({"type": "confirm", "question": question})
        try:
            return self.answers.get(timeout=CONFIRM_TIMEOUT_S)
        except queue.Empty:
            return False
        finally:
            self.waiting = False

    def run_turn(self, message: str) -> None:
        before = len(self.agent.messages)
        try:
            self.events.put({"type": "answer", "text": self.agent.turn(message)})
        except openai.APIError as e:
            del self.agent.messages[before:]  # forget the unfinished turn; the user can retry
            self.events.put({"type": "error", "text": f"LLM unavailable: {agent.llm_error(e)}"})
        except Exception as e:  # the page must always get an end to the turn
            del self.agent.messages[before:]
            self.events.put({"type": "error", "text": f"{type(e).__name__}: {e}"})
        finally:
            self.events.put(None)

    def stream(self, message: str):
        """Yields one JSON line per event. Holds self.busy, taken by the endpoint."""
        try:
            with ProgressOutput(self.events):
                threading.Thread(target=self.run_turn, args=(message,), daemon=True).start()
                while (event := self.events.get()) is not None:
                    yield json.dumps(event) + "\n"
        finally:
            self.busy.release()


class ProgressOutput:
    """Sends what the agent prints to the page instead of the terminal."""

    consoles = (agent.console, verify.console, chat.console)

    def __init__(self, events: queue.Queue):
        self.events = events
        self.partial = ""

    def write(self, text: str) -> int:
        lines = (self.partial + text).split("\n")
        self.partial = lines.pop()
        for line in lines:
            if line.strip():
                self.events.put({"type": "progress", "text": line.rstrip()})
        return len(text)

    def flush(self) -> None:
        pass

    def __enter__(self):
        self.saved = [(c.file, c.width) for c in self.consoles]
        for c in self.consoles:
            c.file, c.width = self, PROGRESS_WIDTH

    def __exit__(self, *exc):
        for c, (file, width) in zip(self.consoles, self.saved, strict=True):
            c.file, c.width = file, width


web_chat = WebChat()


def finite(value):
    """Lost pings are recorded as infinite latency, which JSON cannot carry: send null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [finite(v) for v in value]
    return value


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/slices")
def deploy(body: SliceRequest) -> dict:
    return finite(asdict(agent.run_agent(body.request, DURATION_S, body.replaces)))


@app.get("/slices")
def list_slices() -> dict:
    return chat.list_slices()


@app.delete("/slices/{name}")
def remove(name: str) -> dict:
    if not agent.remove_slice(name):
        raise HTTPException(404, f"no deployed slice named {name}")
    return {"removed": name}


@app.get("/status")
def status() -> dict:
    current = chat.live_status()
    if "error" in current:
        raise HTTPException(503, current["error"])
    return finite(current)


@app.get("/", include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(PAGE)


@app.post("/chat")
def chat_turn(body: ChatMessage) -> StreamingResponse:
    if not web_chat.busy.acquire(blocking=False):
        raise HTTPException(409, "still working on the previous request")
    return StreamingResponse(web_chat.stream(body.message), media_type="application/x-ndjson")


@app.post("/chat/confirm")
def chat_confirm(body: ConfirmAnswer) -> dict:
    if not web_chat.waiting:
        raise HTTPException(409, "nothing is waiting for an answer")
    web_chat.answers.put(body.yes)
    return {"answered": body.yes}
