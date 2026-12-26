"""Isolated OpenAI-compatible client gateway supporting full-corpus completions, fallback tiers, quota breakers, Vision, and Embeddings."""

from __future__ import annotations

import asyncio
import base64
import math
import os
import re
import threading
import time
from array import array
from contextlib import contextmanager
from typing import Any, Callable, Iterator

import httpx

from relic.providers.cli_harness import (
    CliHarnessClient,
    harness_config_signature,
    load_cli_harness_specs_from_env,
    load_cli_proactive_gate_spec,
)
from relic.providers.media import VISION_PROMPT, parse_vision_labels

_ENV_ISOLATION_LOCK = threading.Lock()

MAX_QUOTA_SKIP_SECONDS = 1800.0
DEFAULT_RATE_LIMIT_SKIP_SECONDS = 300.0
DEFAULT_CLIENT_TIMEOUT = 180.0

_QUOTA_ERR_RE = re.compile(
    r"(?:quota|rate[\s_-]?limit|too many requests|insufficient[_\s]quota|credit|balance|"
    r"额度用完|配额|超出限额|请求过于频繁)",
    re.IGNORECASE,
)
_HARD_QUOTA_RE = re.compile(
    r"(?:insufficient[_\s]quota|quota.{0,20}(?:exceed|exhaust|limit)|额度用完|余额不足)",
    re.IGNORECASE,
)
_CONTEXT_LEN_RE = re.compile(
    r"(?:maximum context length|context_length_exceeded|too many tokens|prompt is too long|"
    r"context window|input length|token limit|exceeds.{0,24}(?:limit|length|tokens))",
    re.IGNORECASE,
)
_WAIT_SECONDS_RE = re.compile(r"(?:retry|reset|after|in|等待)\s*(\d+(?:\.\d+)?)\s*(s|sec|seconds|秒|m|min|minutes|分钟)", re.IGNORECASE)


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


def is_context_length_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    msg = str(exc or "")
    if status in (400, 413, 422) and _CONTEXT_LEN_RE.search(msg):
        return True
    return bool(_CONTEXT_LEN_RE.search(msg))


def detect_quota_exhausted(exc: Exception) -> tuple[bool, float]:
    """Detect quota / rate-limit errors and return (is_quota_error, skip_seconds <= 1800s)."""
    status = getattr(exc, "status_code", None)
    msg = str(exc or "")
    if status != 429 and not _QUOTA_ERR_RE.search(msg):
        return False, 0.0

    # Check HTTP Retry-After header when available
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers and hasattr(headers, "get"):
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                sec = float(str(ra).strip())
                if math.isfinite(sec) and sec > 0:
                    return True, max(30.0, min(MAX_QUOTA_SKIP_SECONDS, sec))
            except ValueError:
                pass

    m = _WAIT_SECONDS_RE.search(msg)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        sec = val * 60.0 if unit in ("m", "min", "minutes", "分钟") else val
        return True, max(30.0, min(MAX_QUOTA_SKIP_SECONDS, sec))

    if _HARD_QUOTA_RE.search(msg):
        return True, MAX_QUOTA_SKIP_SECONDS
    return True, DEFAULT_RATE_LIMIT_SKIP_SECONDS


class QuotaCircuitBreaker:
    """Temporarily skips a quota-exhausted model pool for up to 30 minutes, resetting immediately on credential change."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._tripped: dict[str, tuple[float, str]] = {}
        self._generations: dict[str, int] = {}

    def generation(self, pool: str) -> int:
        return self._generations.get(pool, 0)

    def is_open(self, pool: str) -> tuple[bool, float, str]:
        entry = self._tripped.get(pool)
        if not entry:
            return False, 0.0, ""
        until, reason = entry
        rem = until - self._clock()
        if rem <= 0:
            self._tripped.pop(pool, None)
            return False, 0.0, ""
        return True, round(rem, 1), reason

    def trip(
        self,
        pool: str,
        seconds: float,
        reason: str = "quota_exhausted",
        *,
        expected_gen: int | None = None,
    ) -> None:
        if expected_gen is not None and self.generation(pool) != expected_gen:
            return
        dur = max(1.0, min(MAX_QUOTA_SKIP_SECONDS, float(seconds)))
        self._tripped[pool] = (self._clock() + dur, reason)

    def reset(self, pool: str | None = None) -> None:
        if pool is None:
            for k in list(self._generations.keys()) + list(self._tripped.keys()):
                self._generations[k] = self._generations.get(k, 0) + 1
            self._tripped.clear()
        else:
            self._generations[pool] = self._generations.get(pool, 0) + 1
            self._tripped.pop(pool, None)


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


class OpenAICompatGateway:
    """Hot-reloadable LLM/Vision/Embedding gateway with optional backup/relay fallback pools and quota breaker."""

    def __init__(
        self,
        api_provider: Callable[[], dict[str, Any]],
        *,
        allow_models: bool = True,
    ) -> None:
        self.api_provider = api_provider
        self.allow_models = bool(allow_models)
        self._cached_sig: tuple[Any, ...] | None = None
        self._client: Any = None
        self._relay_sig: tuple[str, str, str] | None = None
        self._relay_client: Any = None
        self._harness_sig: tuple[str, ...] | None = None
        self._harness_client: CliHarnessClient | None = None
        self._retired_clients: dict[int, Any] = {}
        self._retire_tasks: set[asyncio.Task[Any]] = set()
        self.quota_breaker = QuotaCircuitBreaker()

    def _schedule_retire(self, client: Any) -> None:
        if client is None:
            return
        cid = id(client)
        self._retired_clients[cid] = client
        try:
            t = asyncio.get_running_loop().create_task(self._retire_client_later(cid, client))
            self._retire_tasks.add(t)
            t.add_done_callback(self._retire_tasks.discard)
        except RuntimeError:
            self._retired_clients.pop(cid, None)

    async def _retire_client_later(self, cid: int, client: Any, delay: float = 20.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            pass
        finally:
            self._retired_clients.pop(cid, None)
            try:
                await client.close()
            except Exception:
                pass

    def refresh(self, cfg: dict[str, Any] | None = None) -> tuple[dict[str, Any], Any]:
        if not self.allow_models:
            return {}, None
        if cfg is None:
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
            self.quota_breaker.reset("primary")
            self.quota_breaker.reset("fast")
            self.quota_breaker.reset("backup")
            old_client = self._client
            new_client = None
            if cfg.get("base_url") and cfg.get("api_key") and (
                cfg.get("chat_model") or cfg.get("vision_model") or cfg.get("embedding_model")
            ):
                try:
                    new_client = make_openai_client(
                        cfg["api_key"], cfg["base_url"], timeout=DEFAULT_CLIENT_TIMEOUT
                    )
                except Exception:
                    self._client = None
                    self._schedule_retire(old_client)
                    return dict(cfg), None
            self._cached_sig = sig
            self._client = new_client
            self._schedule_retire(old_client)
        return dict(cfg), self._client

    def relay_snapshot(self) -> tuple[Any, str]:
        """Return optional (relay_client, relay_model) configured via RELIC_RELAY_* env vars."""
        if not self.allow_models:
            return None, ""
        base = (os.getenv("RELIC_RELAY_BASE_URL") or "").strip()
        key = (os.getenv("RELIC_RELAY_API_KEY") or "").strip()
        model = (os.getenv("RELIC_RELAY_MODEL") or "").strip()
        sig = (base, key, model)
        if sig != self._relay_sig:
            self._relay_sig = sig
            self.quota_breaker.reset("relay")
            old_relay = self._relay_client
            self._relay_client = None
            self._schedule_retire(old_relay)
            if base and key and model:
                self._relay_client = make_openai_client(
                    key, base, timeout=_env_float("RELIC_RELAY_TIMEOUT", 180.0)
                )
        return self._relay_client, model

    def _harness_specs(self, override: dict[str, Any] | None) -> list[dict[str, Any]]:
        sig = harness_config_signature(override)
        old = self._harness_client
        specs = load_cli_harness_specs_from_env(
            env_float=_env_float, harness_cfg=override,
            client_override=old if sig == self._harness_sig else None,
        )
        client = specs[0]["client"] if specs else None
        if client is not old:
            self._schedule_retire(old)
            if self._harness_sig is not None:
                for pool in {spec["pool"] for spec in specs}:
                    self.quota_breaker.reset(pool)
            self._harness_client = client
        self._harness_sig = sig
        return specs

    def tier_specs(self, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Build the ordered model fallback chain for inference and the console."""
        if not self.allow_models:
            return []
        cfg, client = self.refresh(cfg)
        chat_model = str(cfg.get("chat_model") or "").strip()
        specs: list[dict[str, Any]] = []
        harness_specs = self._harness_specs(cfg.get("harness"))
        if harness_specs:
            for hs in harness_specs:
                pool = str(hs["pool"])
                specs.append({**hs, "pool_gen": self.quota_breaker.generation(pool)})
            # When a CLI harness leads, the panel OpenAI-compatible model acts as the relay fallback tier.
            if client and chat_model:
                specs.append(
                    {
                        "tier": "relay",
                        "pool": "primary",
                        "pool_gen": self.quota_breaker.generation("primary"),
                        "kind": "openai",
                        "client": client,
                        "model": chat_model,
                        "timeout": _env_float("RELIC_RELAY_TIMEOUT", 180.0),
                        "fast_mode": False,
                    }
                )
            relay_client, relay_model = self.relay_snapshot()
            if relay_client and relay_model:
                specs.append(
                    {
                        "tier": "relay",
                        "pool": "relay",
                        "pool_gen": self.quota_breaker.generation("relay"),
                        "kind": "openai",
                        "client": relay_client,
                        "model": relay_model,
                        "timeout": _env_float("RELIC_RELAY_TIMEOUT", 180.0),
                        "fast_mode": False,
                    }
                )
            return specs

        if client and chat_model:
            primary_to = _env_float("RELIC_PRIMARY_TIMEOUT", 120.0)
            fast_to = _env_float("RELIC_FAST_TIMEOUT", 45.0)
            fast_model = (os.getenv("RELIC_FAST_MODEL") or "").strip() or chat_model
            fast_pool = "primary" if fast_model == chat_model else "fast"
            specs.append(
                {
                    "tier": "primary",
                    "pool": "primary",
                    "pool_gen": self.quota_breaker.generation("primary"),
                    "kind": "openai",
                    "client": client,
                    "model": chat_model,
                    "timeout": primary_to,
                    "fast_mode": False,
                }
            )
            specs.append(
                {
                    "tier": "fast",
                    "pool": fast_pool,
                    "pool_gen": self.quota_breaker.generation(fast_pool),
                    "kind": "openai",
                    "client": client,
                    "model": fast_model,
                    "timeout": fast_to,
                    "fast_mode": True,
                }
            )
            backup_model = (os.getenv("RELIC_BACKUP_MODEL") or "").strip()
            if backup_model and backup_model not in (chat_model, fast_model):
                specs.append(
                    {
                        "tier": "backup",
                        "pool": "backup",
                        "pool_gen": self.quota_breaker.generation("backup"),
                        "kind": "openai",
                        "client": client,
                        "model": backup_model,
                        "timeout": _env_float("RELIC_BACKUP_TIMEOUT", 60.0),
                        "fast_mode": False,
                    }
                )
        relay_client, relay_model = self.relay_snapshot()
        if relay_client and relay_model:
            specs.append(
                {
                    "tier": "relay",
                    "pool": "relay",
                    "pool_gen": self.quota_breaker.generation("relay"),
                    "kind": "openai",
                    "client": relay_client,
                    "model": relay_model,
                    "timeout": _env_float("RELIC_RELAY_TIMEOUT", 180.0),
                    "fast_mode": False,
                }
            )
        return specs

    async def close(self) -> None:
        for t in list(self._retire_tasks):
            t.cancel()
        if self._retire_tasks:
            await asyncio.gather(*list(self._retire_tasks), return_exceptions=True)
        clients = list(self._retired_clients.values())
        self._retired_clients.clear()
        if self._client is not None:
            clients.append(self._client)
            self._client = None
        if self._relay_client is not None:
            clients.append(self._relay_client)
            self._relay_client = None
        if self._harness_client is not None:
            clients.append(self._harness_client)
            self._harness_client = None
        for c in clients:
            try:
                await c.close()
            except Exception:
                pass

    def _harness_clients(self) -> list[CliHarnessClient]:
        # During hot reload, in-flight turns can still own workers on the previous client.
        clients = [c for c in self._retired_clients.values() if isinstance(c, CliHarnessClient)]
        if self._harness_client is not None:
            clients.append(self._harness_client)
        return clients

    async def reset_harness_sessions(self) -> int:
        counts = await asyncio.gather(*(c.reset_sessions() for c in self._harness_clients()))
        return sum(counts)

    def routing_snapshot(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        tiers = []
        for spec in self.tier_specs(cfg):
            opened, remaining, reason = self.quota_breaker.is_open(spec["pool"])
            tiers.append({
                **{k: spec[k] for k in ("tier", "kind", "model", "pool", "timeout")},
                "circuit_open": opened, "circuit_remaining_sec": remaining, "circuit_reason": reason,
            })
        return {
            "tiers": tiers,
            "active_sessions": [s for c in self._harness_clients() for s in c.sessions_snapshot()],
        }

    @property
    def chat_model(self) -> str:
        if not self.allow_models:
            return ""
        cfg, client = self.refresh()
        harness_specs = self._harness_specs(cfg.get("harness"))
        if harness_specs:
            return str(harness_specs[0]["model"] or harness_specs[0]["client"].preset.preset_id)
        if client and cfg.get("chat_model"):
            return str(cfg.get("chat_model") or "")
        _, relay_model = self.relay_snapshot()
        return relay_model

    def _harness_vision_spec(self, harness_cfg: dict[str, Any] | None) -> dict[str, Any] | None:
        if not self.allow_models:
            return None
        specs = self._harness_specs(harness_cfg)
        if not specs:
            return None
        for sp in specs:
            if sp.get("tier") == "fast":
                return sp
        return specs[0]

    @property
    def inline_vision_enabled(self) -> bool:
        """True when CLI harness leads without a separate OpenAI vision_model, so images go inline in the same CLI turn."""
        if not self.allow_models:
            return False
        cfg, client = self.refresh()
        explicit = str(cfg.get("vision_model") or "") if client else ""
        if explicit:
            return False
        return bool(self._harness_specs(cfg.get("harness")))

    @property
    def vision_model(self) -> str:
        if not self.allow_models:
            return ""
        cfg, client = self.refresh()
        explicit = str(cfg.get("vision_model") or "") if client else ""
        if explicit:
            return explicit
        # When CLI harness leads, images are passed inline in the main CLI turn rather than spawning a separate vision process.
        return ""

    def proactive_gate_spec(self, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Return optional lightweight model spec used to gate group proactive interjections before calling primary."""
        if not self.allow_models:
            return None
        eff_cfg, client = self.refresh(cfg)
        harness_specs = self._harness_specs(eff_cfg.get("harness"))
        if harness_specs:
            gate = load_cli_proactive_gate_spec(
                env_float=_env_float,
                client=harness_specs[0]["client"],
                harness_cfg=eff_cfg.get("harness"),
            )
            if gate is not None:
                pool = str(gate["pool"])
                return {**gate, "pool_gen": self.quota_breaker.generation(pool)}
        env_gate = (os.getenv("RELIC_PROACTIVE_GATE_MODEL") or "").strip()
        if env_gate and client:
            return {
                "tier": "proactive_gate",
                "pool": "proactive_gate",
                "pool_gen": self.quota_breaker.generation("proactive_gate"),
                "kind": "openai",
                "client": client,
                "model": env_gate,
                "timeout": _env_float("RELIC_PROACTIVE_GATE_TIMEOUT", 20.0),
            }
        return None

    async def check_proactive_worthwhile(
        self,
        *,
        conversation_block: str,
        bot_name: str,
        cfg: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Run a cheap no-corpus yes/no gate for proactive turns; returns (should_reply, telemetry)."""
        spec = self.proactive_gate_spec(cfg)
        if spec is None:
            return True, {"enabled": False}
        pool = str(spec["pool"])
        pool_gen = int(spec.get("pool_gen", 0))
        model = str(spec["model"])
        timeout = float(spec["timeout"])
        kind = str(spec["kind"])
        is_open, rem_sec, reason = self.quota_breaker.is_open(pool)
        if is_open:
            return False, {
                "enabled": True,
                "model": model,
                "status": "quota_skipped",
                "remaining_sec": rem_sec,
                "reason": reason,
            }

        gate_messages = [
            {
                "role": "system",
                "content": (
                    f"你是群聊里的「{bot_name}」。现在有一次主动插话机会。"
                    "请只看下方最近对话，判断此刻插嘴接话是否自然、有梗或值得回应。"
                    "如果话题与你无关、已经冷场/结束、或插话会很生硬，就不要插话。"
                    "不要调用任何工具，不要解释，只回复一个字：是 或 否。"
                ),
            },
            {
                "role": "user",
                "content": "【最近群聊对话】\n" + conversation_block,
            },
        ]
        t0 = time.monotonic()
        try:
            if kind == "cli_harness":
                raw = await spec["client"].complete(
                    messages=gate_messages,
                    model=model,
                    timeout=timeout,
                    session_key="",
                )
            else:
                resp = await self.create_text_completion(
                    messages=gate_messages,
                    max_tokens=16,
                    model=model,
                    timeout=timeout,
                    client_override=spec["client"],
                )
                msg = resp.choices[0].message if getattr(resp, "choices", None) else None
                raw = getattr(msg, "content", None) if msg is not None else ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            is_quota, skip_sec = detect_quota_exhausted(exc)
            if is_quota:
                self.quota_breaker.trip(pool, skip_sec, reason=type(exc).__name__, expected_gen=pool_gen)
            return False, {
                "enabled": True,
                "model": model,
                "status": "quota_exhausted" if is_quota else "error",
                "error": type(exc).__name__,
                "elapsed_ms": ms,
            }

        ms = int((time.monotonic() - t0) * 1000)
        cleaned = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.DOTALL | re.IGNORECASE).strip()
        lower = cleaned.casefold()
        positive = bool(
            re.match(r"^(?:是|可以|值得|插话|接话|回复|yes|true|y)\b", lower)
            or ("是" in cleaned and "否" not in cleaned and "不" not in cleaned and "沉默" not in cleaned)
        )
        return positive, {
            "enabled": True,
            "model": model,
            "status": "pass" if positive else "reject",
            "reply": cleaned[:40],
            "elapsed_ms": ms,
        }

    def embedding_provider(self) -> tuple[Any, str]:
        cfg, client = self.refresh()
        model = str(cfg.get("embedding_model") or "") if client else ""
        return (client, model) if model else (None, "")

    def embedding_base_url(self) -> str:
        cfg, _ = self.refresh()
        return str(cfg.get("base_url") or "")

    async def create_text_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        max_tokens: int = 2048,
        model: str = "",
        timeout: float = 120.0,
        client_override: Any = None,
        reasoning_effort: str | None = None,
        bot_id: str = "",
    ) -> Any:
        client = client_override
        target_model = model
        if client is None or not target_model:
            cfg, primary_client = self.refresh()
            client = client or primary_client
            target_model = target_model or str(cfg.get("chat_model") or "")
        if not client or not target_model:
            raise RuntimeError("chat model not configured")

        kwargs: dict[str, Any] = {
            "model": target_model,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        thinking_bots = os.getenv("RELIC_DEEPSEEK_THINKING_BOTS", "").split(",")
        if (
            bot_id and bot_id in {name.strip() for name in thinking_bots}
            and target_model == "deepseek-chat"
            and getattr(getattr(client, "base_url", None), "host", None) == "api.deepseek.com"
        ):
            kwargs["extra_body"] = {"thinking": {"type": "enabled"}}
            # Reasoning and the three verified reply candidates share the output budget.
            kwargs["max_tokens"] = max(max_tokens, 8192)
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort

        async def _call(call_kwargs: dict[str, Any]) -> Any:
            return await asyncio.wait_for(
                client.chat.completions.create(**call_kwargs),
                timeout=timeout,
            )

        try:
            return await _call(kwargs)
        except Exception as exc:
            if reasoning_effort and (
                getattr(exc, "status_code", None) in (400, 404, 422) or isinstance(exc, TypeError)
            ):
                fallback_kwargs = dict(kwargs)
                fallback_kwargs.pop("reasoning_effort", None)
                return await _call(fallback_kwargs)
            raise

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
        if not self.allow_models:
            return ""
        cfg, client = self.refresh()
        vmodel = str(cfg.get("vision_model") or "")
        if client and vmodel:
            if self.quota_breaker.is_open("primary")[0]:
                return ""
            pool_gen = self.quota_breaker.generation("primary")
            url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            try:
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
            except Exception as exc:
                is_quota, skip_sec = detect_quota_exhausted(exc)
                if is_quota:
                    self.quota_breaker.trip("primary", skip_sec, reason=type(exc).__name__, expected_gen=pool_gen)
                raise
            return parse_vision_labels(result.choices[0].message.content or "")
        hspec = self._harness_vision_spec(cfg.get("harness"))
        if hspec is None:
            return ""
        pool = str(hspec["pool"])
        if self.quota_breaker.is_open(pool)[0]:
            return ""
        pool_gen = self.quota_breaker.generation(pool)
        try:
            return await hspec["client"].describe_image(
                jpeg,
                model=str(hspec["model"]),
                timeout=25.0,
            )
        except Exception as exc:
            is_quota, skip_sec = detect_quota_exhausted(exc)
            if is_quota:
                self.quota_breaker.trip(pool, skip_sec, reason=type(exc).__name__, expected_gen=pool_gen)
            raise
