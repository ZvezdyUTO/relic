"""Overview, supported platform catalog, and shared LLM API config routes."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from relic import APP_VERSION
from relic.domain.settings import effective_chat_model_override, replace_chat_models
from relic.providers.openai_compat import fetch_openai_models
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
                        "reply_mode": st.get("reply_mode", "corpus"),
                        "allow_harness_tools": bool(st.get("allow_harness_tools", False)),
                        "live_reply": st["live_reply"],
                        "dry_run_in_observe": st.get("dry_run_in_observe", False),
                        "enabled_group_count": len(st["enabled_groups"]),
                        "corpus_total": batch_info["total_pairs"],
                        "has_persona_memory": bool(mem.get("summary")),
                    }
                except Exception:
                    extra = {
                        "reply_mode": "corpus",
                        "allow_harness_tools": False,
                        "live_reply": False,
                        "dry_run_in_observe": False,
                        "enabled_group_count": 0,
                        "corpus_total": 0,
                        "has_persona_memory": False,
                    }
                bots.append({**card, **rt, **extra})
            return {
                "version": APP_VERSION,
                "platforms": ctx.manager.platforms.list_descriptors(),
                "bots": bots,
                "api": api_pub,
            }

        return await asyncio.to_thread(_collect)

    # Keep the target seen in a switch confirmation stable through the room write.
    model_writes = asyncio.Lock()

    def model_rooms() -> list[dict[str, Any]]:
        rooms = []
        for card in ctx.reg.cards():
            bid = card["bot_id"]
            try:
                panel = ctx.manager.get_panel_cached(bid)
            except KeyError:
                continue  # A role can disappear between the registry and panel reads.
            rev, state = panel.state()
            names = panel.list_rooms()
            for chat in state["enabled_groups"]:
                rooms.append({
                    "bot_id": bid, "bot_name": card["name"], "chat_key": chat,
                    "group_name": names.get(chat) or chat, "rev": rev,
                    "reply_mode": state.get("reply_mode", "corpus"),
                    "override": effective_chat_model_override(state["group_policies"], chat) or {},
                })
        return rooms

    async def harness_state() -> dict[str, Any]:
        cfg = await asyncio.to_thread(ctx.reg.get_api_config)
        return {
            "config": cfg["harness"], "api": await asyncio.to_thread(ctx.reg.api_config_public),
            "runtime": await ctx.manager.harness_runtime_summary(cfg),
            "rooms": await asyncio.to_thread(model_rooms),
        }

    @router.get("/api/models/state")
    @router.get("/api/harness")
    async def get_harness() -> dict[str, Any]:
        return await harness_state()

    @router.post("/api/models/room")
    async def save_room_models(request: Request) -> Any:
        body = await read_json_bounded(request)
        bid, chat = body.get("bot_id"), body.get("chat_key")
        if (not isinstance(bid, str) or not bid or not isinstance(chat, str) or not chat
                or type(body.get("rev")) is not int or type(body.get("config_rev")) is not int):
            raise HTTPException(400, "缺少角色、群聊或修订号")

        def save(catalogs: dict) -> None:
            config = ctx.reg.get_harness_config()
            panel = ctx.get_panel(bid)
            rev, state = panel.state()
            if rev != body["rev"] or config["rev"] != body["config_rev"]:
                raise RuntimeError("角色或 Harness 配置已变更，请刷新再改")
            if chat not in state["enabled_groups"]:
                raise HTTPException(404, "群聊未启用")
            policies = state["group_policies"]
            previous = policies.get(chat, {})
            policy = replace_chat_models(previous, body.get("override"))
            if body["override"]:
                backend = policy.get("model_backend")
                if not any(h["enabled"] and backend == "acp:" + h["id"] for h in config["harnesses"]):
                    raise ValueError("请选择已启用的 Harness")
                models = catalogs.get(backend, set())
                for key in ("gate_model_id", "model_id"):
                    if (policy.get(key) and policy[key] not in models
                            and (backend != previous.get("model_backend") or policy[key] != previous.get(key))):
                        raise ValueError("所选模型不在此 Harness 目录中，请刷新目录")
            if policy:
                policies[chat] = policy
            else:
                policies.pop(chat, None)
            panel.save(rev, state)

        try:
            async with model_writes, ctx.manager.lock_for(bid):
                harnesses = ctx.manager.acp_pool.runtime_snapshot()["harnesses"]
                catalogs = {"acp:" + h["id"]: {m["id"] for m in h["catalog"].get("models", [])} for h in harnesses}
                await asyncio.to_thread(save, catalogs)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        ctx.manager.model_bus.emit("config", {})
        return await harness_state()

    @router.post("/api/harness")
    async def save_harness(request: Request) -> Any:
        body = await read_json_bounded(request)
        async with model_writes:
            try:
                if body.get("reset_to_env") is True and len(body) == 1:
                    new_cfg = await asyncio.to_thread(ctx.reg.reset_harness_config)
                else:
                    if "harnesses" not in body:
                        raise ValueError("请填写 Harness 列表")
                    new_cfg = await asyncio.to_thread(ctx.reg.save_harness_config, body)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except RuntimeError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
            await ctx.manager.acp_pool.apply_config_hot(new_cfg)
        return await harness_state()

    @router.post("/api/harness/test")
    async def test_harness(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            cfg = body or await asyncio.to_thread(ctx.reg.get_harness_config)
            return await ctx.manager.acp_pool.probe_harness(cfg)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/harness/reset-sessions")
    async def reset_harness_sessions(request: Request) -> dict[str, Any]:
        await read_json_bounded(request)
        return {"ok": True, "closed": await ctx.manager.reset_harness_sessions()}

    @router.get("/api/models/stream")
    async def model_stream(request: Request) -> StreamingResponse:
        bus = ctx.manager.model_bus

        async def events():
            queue = bus.subscribe()
            try:
                kind = "snapshot"
                while not bus.closed and not await request.is_disconnected():
                    runtime = await ctx.manager.harness_runtime_summary()
                    frame = {"type": kind, "ts": time.time(), "runtime": runtime}
                    yield f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
                    kind = "heartbeat"
                    deadline = time.monotonic() + 15
                    while (remaining := deadline - time.monotonic()) > 0:
                        if bus.closed or await request.is_disconnected():
                            return
                        try:
                            event = await asyncio.wait_for(queue.get(), min(remaining, 2.0))
                        except TimeoutError:
                            continue
                        if event is None:
                            return
                        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @router.post("/api/models/harnesses/{harness_id}/refresh")
    async def refresh_harness(harness_id: str, request: Request) -> dict:
        await read_json_bounded(request)
        try:
            harness = await ctx.manager.acp_pool.refresh_harness(harness_id)
        except KeyError:
            raise HTTPException(404, "Harness 未启用或不存在") from None
        except Exception as exc:
            raise HTTPException(502, f"连接 Harness 失败，检查命令和参数（{type(exc).__name__}）") from exc
        return {"harness": harness, "runtime": await ctx.manager.harness_runtime_summary()}

    @router.post("/api/models/harnesses/{harness_id}/efforts")
    async def model_efforts(harness_id: str, request: Request) -> dict:
        body = await read_json_bounded(request)
        model_id = body.get("model_id")
        if not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 160 or not model_id.isprintable():
            raise HTTPException(400, "请指定有效的模型 ID")
        try:
            efforts = await ctx.manager.acp_pool.model_efforts(harness_id, model_id.strip())
        except KeyError:
            raise HTTPException(404, "Harness 未启用或不存在") from None
        except Exception as exc:
            raise HTTPException(502, f"无法获取推理强度（{type(exc).__name__}）") from exc
        return {"model_id": model_id.strip(), "efforts": efforts}

    async def session_key(request: Request) -> tuple[str, str]:
        body = await read_json_bounded(request)
        key, hid = body.get("session_key"), body.get("harness_id")
        if not all(isinstance(v, str) and v for v in (key, hid)):
            raise HTTPException(400, "请指定会话和 Harness")
        return key, hid

    @router.post("/api/models/sessions/cancel")
    async def cancel_session(request: Request) -> dict:
        return {"ok": await ctx.manager.acp_pool.cancel_session(*await session_key(request))}

    @router.post("/api/models/sessions/close")
    async def close_session(request: Request) -> dict:
        return {"ok": await ctx.manager.acp_pool.close_session(*await session_key(request))}

    @router.post("/api/models/quota/reset")
    async def reset_quota(request: Request) -> dict:
        body = await read_json_bounded(request)
        pool = body.get("pool", "")
        if not isinstance(pool, str) or len(pool) > 80 or not pool.isprintable():
            raise HTTPException(400, "额度池名称无效")
        pool = pool.strip() or None
        ctx.manager.quota_breaker.reset(pool)
        ctx.manager.model_bus.emit("quota_reset", {"pool": pool})
        return {"ok": True, "runtime": await ctx.manager.harness_runtime_summary()}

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
        ctx.manager.model_bus.emit("config", {})
        return {"api": pub}

    async def api_credentials(body: dict) -> tuple[str, str, str]:
        current = await asyncio.to_thread(ctx.reg.get_api_config)
        provided_key = _opt_str(body, "api_key").strip()
        base = _opt_str(body, "base_url", "" if provided_key else current["base_url"]).strip()
        if provided_key and not base:
            raise ValueError("测试新 API Key 时必须明确填写 API Base URL")
        if not base or not (provided_key or current["api_key"]):
            raise ValueError("请先填写 Base URL 和 API Key")
        origin = url_origin(base)
        if not origin or origin[0] not in ("http", "https"):
            raise ValueError("Base URL 需以 http:// 或 https:// 开头")
        if not provided_key and origin != url_origin(current["base_url"]):
            raise ValueError("更换或首次指定 API 域名/端口时不能复用旧 Key，请先填写新的 API Key")
        return base, provided_key or current["api_key"], current["chat_model"]

    @router.post("/api/models/api-models")
    async def api_models(request: Request) -> dict:
        try:
            base, key, _ = await api_credentials(await read_json_bounded(request))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            async with asyncio.timeout(10):
                return {"models": await fetch_openai_models(base, key)}
        except TimeoutError:
            raise HTTPException(504, "获取模型列表超时，请检查接口地址") from None
        except Exception as exc:
            raise HTTPException(502, "无法获取模型列表，请检查接口地址、密钥和 /models 支持情况") from exc

    @router.post("/api/api-config/test")
    async def test_api_config(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            base_url, api_key, default_model = await api_credentials(body)
            model = _opt_str(body, "chat_model").strip() or default_model
            if not model:
                raise ValueError("请先填写对话模型名称")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            return await ctx.api_tester(base_url, api_key, model)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            detail = f"{type(exc).__name__} (HTTP {status})" if status else type(exc).__name__
            return JSONResponse({"error": f"接口测试失败：{detail}"}, status_code=502)

    return router
