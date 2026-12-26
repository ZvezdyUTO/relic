"""Isolated OpenAI-compatible client gateway supporting full-corpus completions, fallback tiers, quota breakers, Vision, and Embeddings."""

from __future__ import annotations

import math
import os
import threading
import time
from array import array
from contextlib import contextmanager
from typing import Any, Iterator

import httpx

_ENV_ISOLATION_LOCK = threading.Lock()

DEFAULT_CLIENT_TIMEOUT = 180.0


def _env_float(name: str, default: float, *, lo: float = 5.0, hi: float = 600.0) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if math.isfinite(val):
            return max(lo, min(hi, val))
    except ValueError:
        pass
    return default


@contextmanager
def isolated_openai_env() -> Iterator[None]:
    """Temporarily strip inherited host OPENAI_* env vars while constructing an SDK client."""
    with _ENV_ISOLATION_LOCK:
        keys = [k for k in list(os.environ) if k.startswith("OPENAI_")]
        saved = {k: os.environ.pop(k) for k in keys}
        try:
            yield
        finally:
            os.environ.update(saved)


def make_openai_client(
    api_key: str,
    base_url: str,
    timeout: float = DEFAULT_CLIENT_TIMEOUT,
) -> Any:
    """Build an isolated AsyncOpenAI client that never inherits host OpenAI credentials/headers."""
    from openai import AsyncOpenAI

    http_client = httpx.AsyncClient(timeout=timeout, trust_env=False)
    with isolated_openai_env():
        return AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            organization=None,
            project=None,
            default_headers={},
            http_client=http_client,
            max_retries=0,
            timeout=timeout,
        )


def unit_vector(values: Any) -> array:
    """Return normalized native float32 unit vector."""
    vec = array("f", values)
    norm = math.sqrt(math.fsum(x * x for x in vec))
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid embedding")
    return array("f", (x / norm for x in vec))


async def embed_text(client: Any, model: str, text: str) -> array:
    response = await client.embeddings.create(model=model, input=text)
    return unit_vector(response.data[0].embedding)


async def test_api_connection(base_url: str, api_key: str, model: str) -> dict[str, Any]:
    """Verify an OpenAI-compatible endpoint using an isolated client."""
    t0 = time.monotonic()
    client = make_openai_client(api_key, base_url, timeout=15)
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "只回复 OK"}],
            max_tokens=12,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        text = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        return {"ok": True, "latency_ms": latency_ms, "reply": text[:60]}
    finally:
        await client.close()


async def fetch_openai_models(base_url: str, api_key: str) -> list[dict[str, str]]:
    client = make_openai_client(api_key, base_url, timeout=15)
    try:
        models = await client.models.list()
        return [{"id": m.id, "name": m.id} for m in models.data]
    finally:
        await client.close()


# Public compatibility imports for existing callers.
from relic.providers.gateway import OpenAICompatGateway
from relic.providers.quota import QuotaCircuitBreaker, detect_quota_exhausted, is_context_length_error
