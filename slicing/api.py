"""Public API of the agent.

    POST   /slices          {"request": "...", "replaces": "name"?}  takes 30-90 s
    GET    /slices          what is deployed
    DELETE /slices/{name}   remove one; calling it is the confirmation
    GET    /status          live measurements
    GET    /health

Compose publishes it on 127.0.0.1 only: there is no login, and it changes the network.
"""

import math
from dataclasses import asdict

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from slicing import agent, chat

DURATION_S = 10

app = FastAPI(title="Intent-based slicing")


class SliceRequest(BaseModel):
    request: str = Field(min_length=1, description="what you want, in plain language")
    replaces: str | None = Field(default=None, description="deployed slice to change")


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
