"""LLM client: any OpenAI-compatible endpoint (NVIDIA NIM by default).

Switching provider = changing LLM_BASE_URL / LLM_MODEL / LLM_API_KEY in .env.
"""

import os

from openai import OpenAI


def client() -> OpenAI:
    key = os.environ.get("LLM_API_KEY")
    if not key:
        raise RuntimeError("LLM_API_KEY is not set: copy .env.example to .env and add your key")
    # Free tiers hiccup with 5xx errors now and then: retry with backoff
    return OpenAI(base_url=os.environ["LLM_BASE_URL"], api_key=key, timeout=60, max_retries=3)


def model() -> str:
    return os.environ["LLM_MODEL"]
