"""Character lifecycle, settings, and room whitelist routes."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from relic.domain.settings import DEFAULT_REPLY_MODE, REPLY_MODES
from relic.domain.trace import EventLogEntry
from relic.storage.registry_repo import is_account_unbound
from relic.web.deps import WebContext
from relic.web.security import read_json_bounded


def _str_field(body: dict[str, Any], key: str) -> str:
    val = body.get(key)
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError(f"字段 {key} 必须是字符串")
    return val.strip()


async def _await_uninterruptible(task: asyncio.Task[Any]) -> Any:
    """Wait for a critical lock-held task to finish even under repeated outer cancellations."""
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


def build_bots_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/bots")
    async def create_or_update_bot(request: Request) -> Any:
        body = await read_json_bounded(request)
        try:
            bot_id = _str_field(body, "bot_id")
            name = _str_field(body, "name")
            platform = _str_field(body, "platform").lower()
            ws_url = _str_field(body, "ws_url")
            http_url = _str_field(body, "http_url")
            webui_url = _str_field(body, "webui_url")
            self_id = _str_field(body, "self_id")
            owner_raw = _str_field(body, "owner")
            reply_mode = _str_field(body, "reply_mode") or DEFAULT_REPLY_MODE
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        if reply_mode not in REPLY_MODES:
            return JSONResponse({"error": "回复模式须为 corpus 或 ai"}, status_code=400)

        platform_config = body.get("platform_config")
        if platform_config is not None and not isinstance(platform_config, dict):
            return JSONResponse({"error": "平台配置格式有误"}, status_code=400)
        access_token = body.get("access_token") if body.get("access_token") is not None else ""
        webui_token = body.get("webui_token") if body.get("webui_token") is not None else ""
        owner = owner_raw or None
        clear_owner = "owner" in body and owner is None
        clear_access_token = bool(body.get("clear_access_token"))
        clear_webui_token = bool(body.get("clear_webui_token"))
        expected_config_rev_raw = body.get("expected_config_rev")
        if expected_config_rev_raw is not None and type(expected_config_rev_raw) is not int:
            return JSONResponse({"error": "配置版本号格式无效"}, status_code=400)
        expected_config_rev: int | None = expected_config_rev_raw

        if not isinstance(access_token, str) or len(access_token) > 256:
            return JSONResponse({"error": "Access Token 格式无效或长度超出限制"}, status_code=400)
        if not isinstance(webui_token, str) or len(webui_token) > 256:
            return JSONResponse({"error": "WebUI Token 格式无效或长度超出限制"}, status_code=400)

        if not bot_id:
            if self_id and re.fullmatch(r"[1-9][0-9]{4,14}", self_id):
                bot_id = "qq_" + self_id
            else:
                return JSONResponse({"error": "请填写角色 ID 或机器人账号 ID"}, status_code=400)

        bot_id_norm = bot_id.strip().lower()

        async def _save_and_start_bot() -> Any:
            async with ctx.manager.lock_for(bot_id_norm):
                existed_before = ctx.reg.get(bot_id_norm) is not None

                def _register_and_init() -> str:
                    saved_id = ctx.reg.register(
                        bot_id_norm,
                        name or bot_id_norm,
                        ws_url,
                        platform=platform,
                        platform_config=platform_config,
                        http_url=http_url,
                        access_token=access_token,
                        webui_url=webui_url,
                        webui_token=webui_token,
                        self_id=self_id,
                        owner=owner,
                        clear_owner=clear_owner,
                        clear_access_token=clear_access_token,
                        clear_webui_token=clear_webui_token,
                        expected_config_rev=expected_config_rev,
                    )
                    if not existed_before:
                        try:
                            panel = ctx.manager.get_panel_cached(saved_id)
                            rev, state = panel.state()
                            # Always stamp the chosen mode and reset sensitive live/tool/chat authorizations
                            # atomically within the same worker call so request cancellation cannot skip reset.
                            state["reply_mode"] = reply_mode
                            state["allow_harness_tools"] = False
                            state["harness_workspace"] = ""
                            state["live_reply"] = False
                            state["dry_run_in_observe"] = False
                            state["enabled_groups"] = []
                            state["private_chat"] = {"enabled": False, "whitelist": []}
                            panel.save(rev, state)
                        except Exception:
                            ctx.reg.delete_bot(saved_id)
                            ctx.manager._panels.pop(saved_id, None)
                            raise
                    return saved_id

                try:
                    bot_id_saved = await asyncio.to_thread(_register_and_init)
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                except RuntimeError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=409)
                except Exception as exc:
                    return JSONResponse(
                        {"error": f"角色初始模式写入失败：{type(exc).__name__}"},
                        status_code=500,
                    )
                try:
                    await ctx.manager._start_bot_unlocked(bot_id_saved)
                except Exception as exc:
                    if not existed_before:
                        ctx.reg.delete_bot(bot_id_saved)
                        ctx.manager._panels.pop(bot_id_saved, None)
                        return JSONResponse(
                            {"error": f"角色运行时初始化失败：{type(exc).__name__}"},
                            status_code=500,
                        )
                    return JSONResponse(
                        {"error": f"配置已保存，但连接启动失败：{type(exc).__name__}", "bot_id": bot_id_saved},
                        status_code=502,
                    )
                return {"bot_id": bot_id_saved}

        return await _await_uninterruptible(asyncio.create_task(_save_and_start_bot()))

    @router.put("/api/bots/{bot_id}/name")
    async def rename_bot(bot_id: str, request: Request) -> dict[str, str]:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        raw = body.get("name")
        name = raw.strip() if isinstance(raw, str) else ""
        if not 1 <= len(name) <= 40 or any(ord(c) < 32 or "\ud800" <= c <= "\udfff" for c in name):
            raise HTTPException(400, "角色名称须为 1–40 字的单行文本")
        async with ctx.manager.lock_for(bid):
            entry = await asyncio.to_thread(ctx.reg.get, bid)
            if not entry:
                raise HTTPException(404, "角色不存在")
            if entry["name"] != body.get("original"):
                raise HTTPException(409, "角色名称已变更，请刷新后重试")
            await asyncio.to_thread(ctx.reg.update_identity, bid, "", name)
            rt = ctx.manager.runtimes.get(bid)
            if rt is not None:
                rt.bot.name = rt.eng.name = name
        return {"name": name}

    @router.post("/api/bots/{bot_id}/unbind")
    async def unbind_bot_account(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        try:
            expected_self_id = _str_field(body, "expected_self_id")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        op_task = asyncio.create_task(
            ctx.manager.unbind_account(bid, expected_self_id=expected_self_id)
        )
        try:
            return await _await_uninterruptible(op_task)
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在") from None
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)

    @router.post("/api/bots/{bot_id}/connect")
    async def connect_bot(bot_id: str) -> Any:
        bid = bot_id.strip().lower()
        op_task = asyncio.create_task(ctx.manager.connect_bot(bid))
        try:
            return await _await_uninterruptible(op_task)
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在") from None
        except Exception as exc:
            return JSONResponse(
                {"error": f"连接启动失败：{type(exc).__name__}"},
                status_code=502,
            )

    @router.delete("/api/bots/{bot_id}")
    async def delete_bot(bot_id: str) -> dict[str, Any]:
        op_task = asyncio.create_task(ctx.manager.delete_bot(bot_id))
        if not await _await_uninterruptible(op_task):
            raise HTTPException(status_code=404, detail="角色不存在")
        return {"ok": True}

    @router.get("/api/bots/{bot_id}/state")
    async def bot_state(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()

        def _read() -> dict[str, Any]:
            store = ctx.get_panel(bid)
            entry = ctx.reg.get(bid)
            if not entry:
                raise HTTPException(status_code=404, detail="角色不存在")
            rev, data = store.state()
            groups = store.list_rooms()
            assets = store.list_assets()
            pcfg = entry.get("platform_config_dict") or {}
            bot_info = {
                "bot_id": entry["bot_id"],
                "name": entry["name"],
                "platform": entry["platform"],
                "platform_config": ctx.reg.public_platform_config(pcfg),
                "self_id": entry["self_id"],
                "ws_url": entry["ws_url"],
                "http_url": entry["http_url"],
                "webui_url": entry["webui_url"],
                "owner": entry["owner"] or "",
                "active": bool(entry["active"]),
                "status": entry["status"],
                "config_rev": int(entry["config_rev"]),
                "account_unbound": is_account_unbound(entry),
                "has_token": bool(entry["access_token"]),
                "has_webui_token": bool(entry["webui_token"]),
                **ctx.manager.runtime_summary(bid),
            }
            return {
                "bot": bot_info,
                "rev": rev,
                "state": data,
                "groups": groups,
                "assets": assets,
                "corpus": store.list_batches(),
                "persona_memory": store.get_persona_memory(),
                "enrichment": ctx.enrichment_payload(bid, store),
            }

        return await asyncio.to_thread(_read)

    @router.post("/api/bots/{bot_id}/save")
    async def save_state(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        async with ctx.manager.lock_for(bid):
            if not ctx.reg.get(bid):
                raise HTTPException(status_code=404, detail="角色不存在")
            epoch = ctx.manager.epoch_for(bid)
            store = ctx.get_panel(bid)
            _, prev_state = await asyncio.to_thread(store.state)
            raw_state = body.get("state")
            prev_tools = prev_state.get("reply_mode") == "ai" and bool(prev_state.get("allow_harness_tools"))
            store_path = str(store.folder / "acp_sessions.json")

            async def _save_and_revoke() -> int:
                saved_rev = await asyncio.to_thread(store.save, body.get("rev"), raw_state)
                # validate_settings updates raw_state in-place; revoke inside the same uninterruptible task
                # so repeated client cancellations cannot release the bot lock before revocation finishes.
                next_state = raw_state if isinstance(raw_state, dict) else {}
                next_tools = next_state.get("reply_mode") == "ai" and bool(next_state.get("allow_harness_tools"))
                prev_ws = str(prev_state.get("harness_workspace") or "")
                next_ws = str(next_state.get("harness_workspace") or "")
                scope_narrowed = (
                    (bool(prev_state.get("live_reply")) and not bool(next_state.get("live_reply")))
                    or bool(set(prev_state.get("enabled_groups") or ()) - set(next_state.get("enabled_groups") or ()))
                    or prev_state.get("private_chat") != next_state.get("private_chat")
                )
                if prev_tools and (not next_tools or prev_ws != next_ws or scope_narrowed):
                    await ctx.manager.acp_pool.revoke_bot_tools(bid, store_path=store_path)
                return saved_rev

            op_task = asyncio.create_task(_save_and_revoke())
            try:
                rev = await _await_uninterruptible(op_task)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except RuntimeError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)
            if ctx.manager.epoch_for(bid) != epoch or not ctx.reg.get(bid):
                raise HTTPException(status_code=409, detail="角色已变更")
            rt = ctx.manager.runtimes.get(bid)
            if rt is not None:
                rt.bot.reschedule_proactive_rooms()
            groups = await asyncio.to_thread(store.list_rooms)

        ctx.manager.model_bus.emit("config", {})
        try:
            st = body.get("state") or {}
            if ctx.manager.epoch_for(bid) == epoch and ctx.reg.get(bid):
                obs = ctx.get_obs(bid)
                mode_lbl = (
                    "全局保险已解除"
                    if st.get("live_reply")
                    else ("全局保险已开启 · 仅试跑" if st.get("dry_run_in_observe") else "全局保险已开启 · 全部静默")
                )
                pc = st.get("private_chat") if isinstance(st.get("private_chat"), dict) else {}
                priv_lbl = " · 私聊已开" if pc.get("enabled") else ""
                reply_mode_lbl = " · AI 直回" if st.get("reply_mode") == "ai" else ""
                await asyncio.to_thread(
                    obs.log_event,
                    EventLogEntry(
                        kind="config",
                        summary=f"保存角色规则（{mode_lbl}{reply_mode_lbl} · 白名单 {len(st.get('enabled_groups') or [])} 个群{priv_lbl}）",
                        detail={
                            "rev": rev,
                            "reply_mode": str(st.get("reply_mode") or DEFAULT_REPLY_MODE),
                            "live_reply": bool(st.get("live_reply")),
                            "private_chat_enabled": bool(pc.get("enabled")),
                        },
                    ),
                )
        except Exception:
            pass
        return {"rev": rev, "groups": groups}

    @router.post("/api/bots/{bot_id}/groups/sync")
    async def sync_groups(bot_id: str) -> Any:
        bid = bot_id.strip().lower()
        ctx.get_panel(bid)
        try:
            groups, synced = await ctx.manager.sync_groups(bid)
            return {"ok": True, "synced": synced, "groups": groups}
        except Exception as exc:
            return JSONResponse({"error": f"同步会话列表失败：{type(exc).__name__}"}, status_code=502)

    return router
