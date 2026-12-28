"""Shared routing and inference for panel HTTP, environment relay and ACP."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict
from typing import Any

import httpx

from relic.domain.harness import harness_from_env, validate_harness_config
from relic.domain.inference import (
    BackendTimeoutError, ImageAttachment, InferenceError, InferenceRequest, InferenceResponse,
    QuotaExceededError, RouteTarget, ToolCallRejectedError, render_system_text, render_user_text,
)
from relic.observability.bus import ModelMonitorBus
from relic.providers import openai_compat
from relic.providers.acp_pool import AcpHarnessPool
from relic.providers.media import VISION_PROMPT, parse_vision_labels
from relic.providers.openai_compat import DEFAULT_CLIENT_TIMEOUT, _env_float
from relic.providers.quota import QuotaCircuitBreaker, classify_error


class OpenAICompatGateway:
    """Hot-reloadable LLM/Vision/Embedding gateway with optional backup/relay fallback pools and quota breaker."""

    def __init__(
        self,
        api_provider: Callable[[], dict[str, Any]],
        *,
        allow_models: bool = True,
        acp_pool: AcpHarnessPool | None = None,
        quota_breaker: QuotaCircuitBreaker | None = None,
        monitor_bus: ModelMonitorBus | None = None,
    ) -> None:
        self.api_provider = api_provider
        self.allow_models = bool(allow_models)
        self._cached_sig: tuple[Any, ...] | None = None
        self._client: Any = None
        self._relay_sig: tuple[str, str, str] | None = None
        self._relay_client: Any = None
        self._harness_cfg: dict | None = None
        self._chat_model = ""
        self.monitor_bus = monitor_bus or ModelMonitorBus()
        self._owns_pool = acp_pool is None
        self.acp_pool = acp_pool or AcpHarnessPool(on_event=self.monitor_bus.emit)
        self._retired_clients: dict[int, Any] = {}
        self._retire_tasks: set[asyncio.Task[Any]] = set()
        self.quota_breaker = quota_breaker or QuotaCircuitBreaker()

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
        harness = validate_harness_config(cfg["harness"]) if cfg.get("harness") else harness_from_env(os.environ)
        self._harness_cfg = harness
        self._chat_model = str(cfg.get("chat_model") or "").strip()
        sig = (
            cfg.get("rev"),
            cfg.get("base_url", ""),
            cfg.get("api_key", ""),
            cfg.get("chat_model", ""),
            cfg.get("vision_model", ""),
            cfg.get("embedding_model", ""),
        )
        self.quota_breaker.sync_config((sig, harness))
        if sig != self._cached_sig:
            old_client = self._client
            new_client = None
            if cfg.get("base_url") and cfg.get("api_key"):
                try:
                    new_client = openai_compat.make_openai_client(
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
            if self._relay_client is not None:
                self.reset_quota("relay")
            old_relay = self._relay_client
            self._relay_client = None
            self._schedule_retire(old_relay)
            if base and key and model:
                self._relay_client = openai_compat.make_openai_client(
                    key, base, timeout=_env_float("RELIC_RELAY_TIMEOUT", 180.0)
                )
        return self._relay_client, model

    def _target(self, tier: str, slot: dict, model: str = "") -> RouteTarget | None:
        backend = slot["backend"]
        model = slot["model"] or model
        if backend.startswith("acp:"):
            hid = backend[4:]
            if not any(h["id"] == hid and h["enabled"] for h in self._harness_cfg["harnesses"]):
                return None
            pool = slot["pool"] or f"{backend}:{model or 'default'}"[:80]
            image = self.acp_pool.supports_image(hid)
            kind = "acp"
        elif backend == "openai" and self._client and model:
            pool = slot["pool"] or ("primary" if model == self._chat_model else tier)
            image = tier == "vision"
            kind = "openai"
        else:
            return None
        return RouteTarget(
            tier, backend, kind, model, effort=slot["effort"], pool=pool,
            pool_gen=self.quota_breaker.generation(pool), timeout=slot["timeout"],
            fast_mode=tier == "fast", supports_image=image,
        )

    def tier_specs(self, cfg: dict | None = None, *, chat_override: Mapping[str, str] | None = None) -> list[RouteTarget]:
        if not self.allow_models:
            return []
        self.refresh(cfg)
        routing = self._harness_cfg["routing"]
        targets = []
        primary = self._target("primary", routing["primary"])
        acp_first = primary is not None and primary.kind == "acp"
        for tier in ("primary", "fast", "backup", "relay"):
            slot = routing[tier]
            if slot["backend"]:
                target = self._target(tier, slot, self._chat_model if slot["backend"] == "openai" else "")
                if target:
                    targets.append(target)
                if target or tier != "primary":
                    continue
                # Disabled ACP routes must not supply a model or pool to panel HTTP.
                slot = {**slot, "model": "", "effort": "", "pool": ""}
            model = ""
            if acp_first:
                if tier == "relay":
                    model = self._chat_model
            elif tier == "primary":
                model = self._chat_model
            elif tier == "fast":
                model = os.getenv("RELIC_FAST_MODEL", "").strip() or (primary.model if primary else self._chat_model)
            elif tier == "backup":
                model = os.getenv("RELIC_BACKUP_MODEL", "").strip()
                if any(t.model == model and t.backend == "openai" for t in targets):
                    continue
            if model:
                timeout = _env_float(f"RELIC_{tier.upper()}_TIMEOUT", slot["timeout"])
                pool = slot["pool"] or next(
                    (t.pool for t in targets if t.backend == "openai" and t.model == model), ""
                )
                target = self._target(tier, {**slot, "backend": "openai", "timeout": timeout, "pool": pool}, model)
                if target:
                    targets.append(target)
        relay, model = self.relay_snapshot()
        if relay and model:
            targets.append(RouteTarget("relay", "relay_env", "openai", model, pool="relay",
                                       pool_gen=self.quota_breaker.generation("relay"),
                                       timeout=_env_float("RELIC_RELAY_TIMEOUT", 180)))
        if chat_override:
            first = targets[0] if targets else None
            backend = chat_override.get("model_backend") or (first.backend if first else "openai")
            base = next((t for t in targets if t.backend == backend), None)
            if backend.startswith("acp:") and routing["primary"]["backend"] != backend:
                # A fast or backup route on this process isn't its default reply model.
                saved = self._harness_cfg["defaults"].get(backend[4:], {})
                default_model, default_effort = saved.get("reply", ""), saved.get("reply_effort", "")
            else:
                default_model, default_effort = (base.model, base.effort) if base else ("", "")
            model = chat_override.get("model_id") or default_model
            effort = chat_override.get("model_effort") or (default_effort if model == default_model else "")
            same = next((t for t in targets if (t.backend, t.model) == (backend, model)), None)
            override = self._target("primary", {
                "backend": backend, "model": model, "effort": effort,
                "pool": same.pool if same else "", "timeout": routing["primary"]["timeout"],
            }, self._chat_model if backend == "openai" else "")
            if chat_override.get("model_fallback") == "none":
                return [override] if override else []
            if override:
                unique = {}
                for target in [override, *targets]:
                    unique.setdefault((target.backend, target.model, target.effort), target)
                targets = list(unique.values())
        return targets

    def _aux_target(self, tier: str, cfg: dict | None = None) -> RouteTarget | None:
        if not self.allow_models:
            return None
        cfg, _ = self.refresh(cfg)
        slot = self._harness_cfg["routing"][tier]
        model = cfg.get("vision_model", "") if tier == "vision" else os.getenv("RELIC_PROACTIVE_GATE_MODEL", "").strip()
        if slot["backend"]:
            return self._target(tier, slot, model if slot["backend"] == "openai" else "")
        if not model:
            return None
        return self._target(tier, {**slot, "backend": "openai",
                                  "timeout": _env_float(f"RELIC_{tier.upper()}_TIMEOUT", slot["timeout"])}, model)

    async def infer(
        self, target: RouteTarget, req: InferenceRequest, *,
        on_progress: Callable[[str], None] | None = None,
        on_tool_activity: Callable[[], None] | None = None,
        expected_tool_epoch: int | None = None,
        is_tool_allowed: Callable[[], bool] | None = None,
    ) -> InferenceResponse:
        if not self.allow_models:
            raise InferenceError("models disabled")
        opened, remaining, _ = self.quota_breaker.is_open(target.pool)
        if opened:
            raise QuotaExceededError("quota_skipped", remaining)
        try:
            if target.kind == "acp":
                if self._harness_cfg is not None:
                    await self.acp_pool.apply_config_hot(self._harness_cfg)
                return await self.acp_pool.infer(
                    target, req, on_progress=on_progress,
                    on_tool_activity=on_tool_activity, expected_tool_epoch=expected_tool_epoch,
                    is_tool_allowed=is_tool_allowed,
                )
            return await self._openai_infer(target, req)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise BackendTimeoutError("Request timed out") from exc
        except Exception as exc:
            if isinstance(exc.__cause__, httpx.TimeoutException):
                raise BackendTimeoutError("Request timed out") from exc
            error = classify_error(exc)
            if isinstance(error, QuotaExceededError):
                self.quota_breaker.trip(target.pool, error.skip_seconds, error.reason, expected_gen=target.pool_gen)
                self.monitor_bus.emit("quota", {"pool": target.pool, "skip_seconds": error.skip_seconds})
            if error is exc:
                raise
            raise error from exc

    async def _openai_infer(self, target: RouteTarget, req: InferenceRequest) -> InferenceResponse:
        client = self._relay_client if target.backend == "relay_env" else self._client
        if client is None:
            raise InferenceError("model unavailable")
        messages = []
        if system := render_system_text(req):
            messages.append({"role": "system", "content": system})
        user = render_user_text(req)
        if req.images and target.supports_image:
            blocks = [{"type": "text", "text": user}]
            for img in req.images:
                url = f"data:{img.mime_type};base64," + base64.b64encode(img.data).decode("ascii")
                blocks.append({"type": "image_url", "image_url": {"url": url}})
            messages.append({"role": "user", "content": blocks})
        elif user:
            messages.append({"role": "user", "content": user})
        result = await self.create_text_completion(
            messages=messages, max_tokens=req.max_tokens, model=target.model, client_override=client,
            timeout=min(req.timeout, target.timeout), reasoning_effort=target.effort or None, bot_id=req.bot_id,
        )
        msg = result.choices[0].message if result.choices else None
        if not req.allow_tools and getattr(msg, "tool_calls", None):
            raise ToolCallRejectedError("tool call rejected")
        return InferenceResponse(getattr(msg, "content", "") or "", target.model, target.effort, target.backend)

    def reset_quota(self, pool: str | None = None) -> None:
        self.quota_breaker.reset(pool)
        self.monitor_bus.emit("quota_reset", {"pool": pool})

    async def close(self) -> None:
        for task in self._retire_tasks:
            task.cancel()
        await asyncio.gather(*self._retire_tasks, return_exceptions=True)
        for client in [*self._retired_clients.values(), self._client, self._relay_client]:
            if client is not None:
                with suppress(Exception):
                    await client.close()
        self._retired_clients.clear()
        self._client = self._relay_client = None
        if self._owns_pool:
            await self.acp_pool.close()

    async def reset_harness_sessions(self) -> int:
        return await self.acp_pool.close_all_sessions()

    def routing_snapshot(self, cfg: dict | None = None) -> dict:
        tiers = []
        for spec in self.tier_specs(cfg):
            opened, remaining, reason = self.quota_breaker.is_open(spec.pool)
            public = asdict(spec)
            public.pop("pool_gen")
            tiers.append({**public, "circuit_open": opened, "circuit_remaining_sec": remaining,
                          "circuit_reason": reason})
        return {"tiers": tiers, **self.acp_pool.runtime_snapshot()}

    @property
    def chat_model(self) -> str:
        targets = self.tier_specs()
        return (targets[0].model or targets[0].backend) if targets else ""

    def inline_vision_enabled(self, chat_override: Mapping[str, str] | None = None) -> bool:
        if self._aux_target("vision"):
            return False
        targets = self.tier_specs(chat_override=chat_override)
        return bool(targets and targets[0].supports_image)

    @property
    def vision_model(self) -> str:
        target = self._aux_target("vision")
        return (target.model or target.backend) if target else ""

    async def describe_image(self, jpeg: bytes) -> str:
        target = self._aux_target("vision")
        if not target or self.quota_breaker.is_open(target.pool)[0]:
            return ""
        req = InferenceRequest("", turn_instruction=VISION_PROMPT, images=(ImageAttachment("image/jpeg", jpeg),),
                               max_tokens=60, timeout=target.timeout)
        return parse_vision_labels((await self.infer(target, req)).text)

    def proactive_gate_spec(
        self, cfg: dict | None = None, *, chat_override: Mapping[str, str] | None = None,
    ) -> RouteTarget | None:
        gate = self._aux_target("proactive_gate", cfg)
        if not self.allow_models or not chat_override:
            return gate
        routing = self._harness_cfg["routing"]
        backend = chat_override.get("model_backend") or routing["primary"]["backend"]
        if not backend.startswith("acp:"):
            return gate
        saved = self._harness_cfg["defaults"].get(backend[4:], {})
        model = chat_override.get("gate_model_id")
        # Legacy reply-only overrides must not silently enable a disabled gate.
        if not model and not saved and gate is None:
            return None
        base = gate if gate and gate.backend == backend else None
        default_model = base.model if base else saved.get("gate", "")
        effort = base.effort if base else saved.get("gate_effort", "")
        model = model or default_model
        override = self._target("proactive_gate", {
            "backend": backend, "model": model,
            "effort": chat_override.get("gate_model_effort") or (effort if model == default_model else ""),
            "pool": base.pool if base and model == base.model else "",
            "timeout": routing["proactive_gate"]["timeout"],
        })
        if chat_override.get("model_fallback") == "none":
            return override
        return override or gate

    async def check_proactive_worthwhile(
        self, *, conversation_block: str, bot_name: str, cfg: dict | None = None,
        chat_override: Mapping[str, str] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        spec = self.proactive_gate_spec(cfg, chat_override=chat_override)
        if spec is None:
            return True, {"enabled": False}
        model = spec.model
        opened, rem_sec, reason = self.quota_breaker.is_open(spec.pool)
        if opened:
            return False, {"enabled": True, "model": model, "status": "quota_skipped",
                           "remaining_sec": rem_sec, "reason": reason}
        req = InferenceRequest(
            f"你是群聊里的「{bot_name}」。现在有一次主动插话机会。"
            "请只看下方最近对话，判断此刻插嘴接话是否自然、有梗或值得回应。"
            "如果话题与你无关、已经冷场/结束、或插话会很生硬，就不要插话。"
            "不要调用任何工具，不要解释，只回复一个字：是 或 否。",
            conversation_block=conversation_block, max_tokens=16, timeout=spec.timeout,
        )
        t0 = time.monotonic()
        try:
            raw = (await self.infer(spec, req)).text
        except InferenceError as exc:
            return False, {
                "enabled": True, "model": model,
                "status": "quota_exhausted" if isinstance(exc, QuotaExceededError) else "error",
                "error": type(exc).__name__, "elapsed_ms": int((time.monotonic() - t0) * 1000),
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
