"""Overview, supported platform catalog, and shared LLM API config routes."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from relic import APP_VERSION
from relic.domain.harness import HARNESS_PRESETS
from relic.providers.cli_harness import probe_cli_harness
from relic.storage.registry_repo import url_origin
from relic.web.deps import WebContext
from relic.web.security import read_json_bounded


def _opt_str(body: dict[str, Any], key: str, default: str = "") -> str:
    val = body.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"字段 {key} 格式必须为字符串")
    return val


def build_system_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/platforms")
    async def platforms() -> dict[str, Any]:
        return {"platforms": ctx.manager.platforms.list_descriptors()}

    @router.get("/api/overview")
    async def overview() -> dict[str, Any]:
        def _collect() -> dict[str, Any]:
            api_pub = ctx.reg.api_config_public()
            bots: list[dict[str, Any]] = []
            for card in ctx.reg.cards():
                rt = ctx.manager.runtime_summary(card["bot_id"])
                try:
                    p = ctx.manager.get_panel_cached(card["bot_id"])
                    _, st = p.state()
                    batch_info = p.list_batches()
                    mem = p.get_persona_memory()
                    extra = {
                        "connected": rt["connected"],
                        "live_reply": st["live_reply"],
                        "dry_run_in_observe": st.get("dry_run_in_observe", False),
                        "enabled_group_count": len(st["enabled_groups"]),
                        "corpus_total": batch_info["total_pairs"],
                        "has_persona_memory": bool(mem.get("summary")),
                    }
                except Exception:
                    extra = {
                        "connected": rt["connected"],
                        "live_reply": False,
                        "dry_run_in_observe": False,
                        "enabled_group_count": 0,
                        "corpus_total": 0,
                        "has_persona_memory": False,
                    }
                bots.append({**card, **extra})
            return {
                "version": APP_VERSION,
                "platforms": ctx.manager.platforms.list_descriptors(),
                "bots": bots,
                "api": api_pub,
            }

        return await asyncio.to_thread(_collect)

    async def harness_state() -> dict[str, Any]:
        cfg = await asyncio.to_thread(ctx.reg.get_api_config)
        return {"config": cfg["harness"], "runtime": await ctx.manager.harness_runtime_summary(cfg)}

    @router.get("/api/harness")
    async def get_harness() -> dict[str, Any]:
        return {**await harness_state(), "presets": HARNESS_PRESETS}

    @router.post("/api/harness")
    async def save_harness(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            if body.get("reset_to_env") is True and len(body) == 1:
                await asyncio.to_thread(ctx.reg.reset_harness_config)
            else:
                if "enabled" not in body:
                    raise ValueError("请明确指定是否启用 Harness")
                await asyncio.to_thread(ctx.reg.save_harness_config, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {**await harness_state(), "api": await asyncio.to_thread(ctx.reg.api_config_public)}

    @router.post("/api/harness/test")
    async def test_harness(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            cfg = body or await asyncio.to_thread(ctx.reg.get_harness_config)
            return await probe_cli_harness(cfg)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/harness/reset-sessions")
    async def reset_harness_sessions(request: Request) -> dict[str, Any]:
        await read_json_bounded(request)
        return {"ok": True, "closed": await ctx.manager.reset_harness_sessions()}

    @router.get("/api/api-config")
    async def get_api_config() -> dict[str, Any]:
        return await asyncio.to_thread(ctx.reg.api_config_public)

    @router.post("/api/api-config")
    async def save_api_config(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            base_url = _opt_str(body, "base_url", "")
            api_key = body.get("api_key")
            if api_key is not None and not isinstance(api_key, str):
                raise ValueError("API Key 格式必须为字符串")
            chat_model = _opt_str(body, "chat_model", "")
            vision_model = _opt_str(body, "vision_model", "")
            emb_raw = body.get("embedding_model")
            if emb_raw is not None and not isinstance(emb_raw, str):
                raise ValueError("向量模型名称格式必须为字符串")
            pub = await asyncio.to_thread(
                ctx.reg.save_api_config,
                base_url,
                api_key,
                chat_model,
                vision_model,
                emb_raw,
                clear_key=bool(body.get("clear_key")),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"api": pub}

    @router.post("/api/api-config/test")
    async def test_api_config(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            provided_key = _opt_str(body, "api_key", "").strip()
            provided_base = _opt_str(body, "base_url", "").strip()
            provided_model = _opt_str(body, "chat_model", "").strip()
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        current = await asyncio.to_thread(ctx.reg.get_api_config)
        model = provided_model or current["chat_model"]
        if provided_key:
            if not provided_base:
                return JSONResponse(
                    {"error": "测试新 API Key 时必须明确填写 API Base URL"}, status_code=400
                )
            base_url, api_key = provided_base, provided_key
        else:
            base_url = provided_base if "base_url" in body else current["base_url"]
            if (
                current["api_key"]
                and base_url
                and (
                    not current["base_url"]
                    or url_origin(base_url) != url_origin(current["base_url"])
                )
            ):
                return JSONResponse(
                    {"error": "更换或首次指定 API 域名/端口时不能复用旧 Key，请先填写新的 API Key"},
                    status_code=400,
                )
            api_key = current["api_key"]
        if not (base_url and api_key and model):
            return JSONResponse(
                {"error": "请先填写 Base URL、API Key 和对话模型名称"}, status_code=400
            )
        if not re.match(r"^https?://", base_url, re.IGNORECASE):
            return JSONResponse({"error": "Base URL 需以 http:// 或 https:// 开头"}, status_code=400)
        try:
            return await ctx.api_tester(base_url, api_key, model)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__
            return JSONResponse({"error": f"接口测试失败：{detail}"}, status_code=502)

    return router
