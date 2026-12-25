"""Isolated OpenAI-compatible client gateway supporting hot-reloaded config, JSON fallback, Vision, and Embeddings."""

from __future__ import annotations

import asyncio
import base64
import math
import os
import threading
import time
from array import array
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import httpx

from relic.providers.media import VISION_PROMPT, parse_vision_labels

_ENV_ISOLATION_LOCK = threading.Lock()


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


def make_openai_client(api_key: str, base_url: str, timeout: float = 18.0) -> Any:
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


class OpenAICompatGateway:
    """Hot-reloadable LLM/Vision/Embedding gateway bound to a dynamic config provider."""

    def __init__(self, api_provider: Callable[[], dict[str, Any]]) -> None:
        self.api_provider = api_provider
        self._cached_sig: tuple[Any, ...] | None = None
        self._client: Any = None
        self._cfg: dict[str, Any] = {}
        self._retired_clients: set[Any] = set()
        self._retire_tasks: set[asyncio.Task[Any]] = set()

    async def _retire_client_later(self, client: Any, delay: float = 20.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass
        finally:
            self._retired_clients.discard(client)
            try:
                await client.close()
            except Exception:
                pass

    def refresh(self) -> tuple[dict[str, Any], Any]:
        cfg = self.api_provider() if callable(self.api_provider) else {}
        sig = (
            cfg.get("rev"),
            cfg.get("base_url", ""),
            cfg.get("api_key", ""),
            cfg.get("chat_model", ""),
            cfg.get("vision_model", ""),
            cfg.get("embedding_model", ""),
        )
        if sig != self._cached_sig:
            self._cached_sig = sig
            self._cfg = dict(cfg)
            old_client = self._client
            self._client = None
            if old_client is not None:
                self._retired_clients.add(old_client)
                try:
                    t = asyncio.get_running_loop().create_task(self._retire_client_later(old_client))
                    self._retire_tasks.add(t)
                    t.add_done_callback(self._retire_tasks.discard)
                except RuntimeError:
                    self._retired_clients.discard(old_client)
            if cfg.get("base_url") and cfg.get("api_key") and (
                cfg.get("chat_model") or cfg.get("vision_model") or cfg.get("embedding_model")
            ):
                self._client = make_openai_client(cfg["api_key"], cfg["base_url"], timeout=18)
        return dict(self._cfg), self._client

    async def close(self) -> None:
        for t in list(self._retire_tasks):
            t.cancel()
        if self._retire_tasks:
            await asyncio.gather(*list(self._retire_tasks), return_exceptions=True)
        clients = list(self._retired_clients)
        self._retired_clients.clear()
        if self._client is not None:
            clients.append(self._client)
            self._client = None
        for c in clients:
            try:
                await c.close()
            except Exception:
                pass

    @property
    def chat_model(self) -> str:
        cfg, client = self.refresh()
        return str(cfg.get("chat_model") or "") if client else ""

    @property
    def vision_model(self) -> str:
        cfg, client = self.refresh()
        return str(cfg.get("vision_model") or "") if client else ""

    def embedding_provider(self) -> tuple[Any, str]:
        cfg, client = self.refresh()
        model = str(cfg.get("embedding_model") or "") if client else ""
        return (client, model) if model else (None, "")

    def embedding_base_url(self) -> str:
        cfg, _ = self.refresh()
        return str(cfg.get("base_url") or "")

    async def create_json_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        max_tokens: int,
        model: str = "",
        prefer_json_mode: bool = True,
    ) -> Any:
        cfg, client = self.refresh()
        target_model = model or str(cfg.get("chat_model") or "")
        if not client or not target_model:
            raise RuntimeError("chat model not configured")
        if not prefer_json_mode:
            return await client.chat.completions.create(
                model=target_model,
                max_tokens=max_tokens,
                messages=messages,
            )
        try:
            return await client.chat.completions.create(
                model=target_model,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=messages,
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in (400, 404, 422) or isinstance(exc, TypeError):
                return await client.chat.completions.create(
                    model=target_model,
                    max_tokens=max_tokens,
                    messages=messages,
                )
            raise

    async def create_tool_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 360,
        model: str = "",
        tool_choice: str = "required",
    ) -> Any:
        cfg, client = self.refresh()
        target_model = model or str(cfg.get("chat_model") or "")
        if not client or not target_model:
            raise RuntimeError("chat model not configured")
        try:
            return await client.chat.completions.create(
                model=target_model,
                tools=tools,
                tool_choice=tool_choice,
                max_tokens=max_tokens,
                messages=messages,
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if tool_choice == "required" and (status in (400, 404, 422) or isinstance(exc, TypeError)):
                return await client.chat.completions.create(
                    model=target_model,
                    tools=tools,
                    tool_choice="auto",
                    max_tokens=max_tokens,
                    messages=messages,
                )
            raise

    async def describe_image(self, jpeg: bytes) -> str:
        cfg, client = self.refresh()
        vmodel = str(cfg.get("vision_model") or "")
        if not client or not vmodel:
            return ""
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        result = await client.chat.completions.create(
            model=vmodel,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ],
            max_tokens=60,
        )
        return parse_vision_labels(result.choices[0].message.content or "")
