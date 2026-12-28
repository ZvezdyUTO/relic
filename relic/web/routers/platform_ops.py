"""Platform login/status probes (NapCat WebUI + Generic Webhook) and authenticated webhook event ingress."""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from PIL.Image import DecompressionBombError

from relic.domain.settings import QQ_ID_RE
from relic.platforms.onebot.login import login_policy
from relic.platforms.onebot.provisioning import restart_napcat_instance
from relic.platforms.onebot.sender import OneBotSender
from relic.platforms.webhook.driver import verify_webhook_signature
from relic.providers.media import poster
from relic.web.deps import WebContext
from relic.web.routers.bots import _await_uninterruptible
from relic.web.security import MAX_WEBHOOK_BYTES, read_json_bounded, read_raw_bounded


def build_platform_ops_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    async def _avatar_response(url: str) -> Response:
        try:
            async with asyncio.timeout(5):
                data = await OneBotSender.download_url(url, max_bytes=256 * 1024)
                jpeg = await asyncio.to_thread(poster, data, max_side=100)
        except (httpx.HTTPError, OSError, ValueError, DecompressionBombError):
            raise HTTPException(status_code=404, detail="无可用头像") from None
        return Response(content=jpeg, media_type="image/jpeg")

    @router.get("/api/bots/{bot_id}/platform/avatar/{uid}")
    async def qq_avatar(bot_id: str, uid: str) -> Response:
        entry = await asyncio.to_thread(ctx.reg.get, bot_id.strip().lower())
        if not entry or entry["platform"] != "onebot_v11" or not QQ_ID_RE.fullmatch(uid):
            raise HTTPException(status_code=404, detail="无可用头像")
        return await _avatar_response(f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=100")

    @router.get("/api/bots/{bot_id}/platform/group-avatar/{gid}")
    async def qq_group_avatar(bot_id: str, gid: str) -> Response:
        bid = bot_id.strip().lower()

        def known_group() -> bool:
            entry = ctx.reg.get(bid)
            if not entry or entry["platform"] != "onebot_v11":
                return False
            return gid in ctx.get_panel(bid).known_rooms

        if not QQ_ID_RE.fullmatch(gid) or not await asyncio.to_thread(known_group):
            raise HTTPException(status_code=404, detail="无可用头像")
        return await _avatar_response(f"https://p.qlogo.cn/gh/{gid}/{gid}/100")

    async def _guard_login(entry: dict[str, Any], requested: str = "") -> None:
        policy = await asyncio.to_thread(login_policy, ctx.reg, entry, requested)
        if policy.blocked:
            raise HTTPException(status_code=409, detail=policy.blocked)

    async def _platform_status(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        entry = ctx.reg.get(bid)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        driver = ctx.manager.platforms.get(entry["platform"])
        rt = ctx.manager.runtime_summary(bid)
        result = await driver.probe_login_status(
            entry,
            runtime_connected=bool(rt["connected"]),
            webui_client=ctx.napcat,
        )

        rt = ctx.manager.runtime_summary(bid)
        result["runtime_connected"] = bool(rt["connected"])
        result["runtime_online"] = rt["online"]
        if entry["platform"] == "onebot_v11":
            if result.get("online") and entry.get("active") and not rt["connected"]:
                ctx.manager.nudge_bridge_reconnect(bid)
            policy = await asyncio.to_thread(login_policy, ctx.reg, entry)
            result["auto_login"] = policy.auto
            if policy.blocked and not result.get("online"):
                result.update(state="offline", login_error=policy.blocked, errors=[], can_login=False,
                              has_qrcode=False, qrcode_data_uri="", quick_accounts=[])
        return result

    @router.get("/api/bots/{bot_id}/napcat/status")
    @router.get("/api/bots/{bot_id}/platform/status")
    async def napcat_status(bot_id: str) -> dict[str, Any]:
        return await _platform_status(bot_id)

    @router.post("/api/bots/{bot_id}/napcat/refresh-qr")
    async def napcat_refresh_qr(bot_id: str) -> Any:
        bid = bot_id.strip().lower()
        entry = ctx.reg.get(bid)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        driver = ctx.manager.platforms.get(entry["platform"])
        await _guard_login(entry)
        try:
            return await driver.refresh_login_qrcode(entry, webui_client=ctx.napcat)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/bots/{bot_id}/napcat/quick-login")
    async def napcat_quick_login(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        entry = ctx.reg.get(bid)
        if not entry:
            raise HTTPException(status_code=404, detail="角色不存在")
        uin_raw = body.get("uin")
        if uin_raw is not None and not isinstance(uin_raw, (str, int)):
            return JSONResponse({"error": "快速登录账号格式无效"}, status_code=400)
        uin = str(uin_raw or "").strip()
        await _guard_login(entry, uin)
        bound = ctx.reg.get_bound_account(bid) or entry["self_id"] or ""
        driver = ctx.manager.platforms.get(entry["platform"])
        try:
            result = await driver.quick_login(
                entry,
                uin=uin,
                bound_self_id=bound,
                webui_client=ctx.napcat,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": f"快速登录失败：{type(exc).__name__}"}, status_code=502)
        if result.get("ok"):
            ctx.manager.nudge_bridge_reconnect(bid)
        return result

    @router.post("/api/bots/{bot_id}/napcat/restart")
    async def napcat_restart(bot_id: str) -> Any:
        bid = bot_id.strip().lower()

        async def _restart_locked() -> Any:
            async with ctx.manager.lock_for(bid):
                entry = await asyncio.to_thread(ctx.reg.get, bid)
                if not entry:
                    raise HTTPException(status_code=404, detail="角色不存在")
                if entry["platform"] != "onebot_v11":
                    return JSONResponse({"error": "该角色不是 OneBot / NapCat 平台"}, status_code=400)
                await _guard_login(entry)
                reserved = await asyncio.to_thread(ctx.reg.reserved_local_ports, exclude_bot_id=bid)
                try:
                    result = await asyncio.to_thread(
                        restart_napcat_instance,
                        bid,
                        webui_url=entry.get("webui_url", ""),
                        ws_url=entry.get("ws_url", ""),
                        http_url=entry.get("http_url", ""),
                        reserved_ports=reserved,
                        data_dir=ctx.reg.folder,
                    )
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                except Exception as exc:
                    return JSONResponse({"error": f"重启 NapCat 失败：{type(exc).__name__}"}, status_code=500)
                if isinstance(result, dict) and (result.get("webui_url") or result.get("http_url")):
                    await asyncio.to_thread(
                        ctx.reg.sync_napcat_endpoints,
                        bid,
                        webui_url=str(result.get("webui_url") or ""),
                        webui_token=str(result.get("webui_token") or ""),
                        ws_url=str(result.get("ws_url") or ""),
                        http_url=str(result.get("http_url") or ""),
                        access_token=str(result.get("access_token") or ""),
                    )
                return {
                    k: v for k, v in result.items() if k not in ("webui_token", "access_token")
                }

        return await _await_uninterruptible(asyncio.create_task(_restart_locked()))

    @router.post("/api/bots/{bot_id}/napcat/config")
    async def napcat_config(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        wui_url = body.get("webui_url", "")
        if not isinstance(wui_url, str):
            return JSONResponse({"error": "WebUI 地址格式有误"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                ctx.reg.update_webui,
                bid,
                wui_url,
                body.get("webui_token"),
                clear_token=bool(body.get("clear_token")),
            )
            return {"ok": True, **res}
        except KeyError:
            raise HTTPException(status_code=404, detail="角色不存在")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/platforms/webhook/{bot_id}/events")
    async def webhook_event_ingress(bot_id: str, request: Request) -> Any:
        """Dedicated authenticated ingress for Generic Webhook platform bots (atomic per-bot lock)."""
        bid = bot_id.strip().lower()
        raw = await read_raw_bounded(request, max_bytes=MAX_WEBHOOK_BYTES)

        ts_hdr = request.headers.get("x-webhook-timestamp", "").strip()
        sig_hdr = request.headers.get("x-webhook-signature", "").strip()
        auth_hdr = request.headers.get("authorization", "").strip()

        if sig_hdr and not ts_hdr:
            # Explicit legacy unsigned-timestamp HMAC compatibility allowed only when timestamp header is omitted,
            # while any provided X-Webhook-Timestamp must be finite and within +-300s.
            pass
        if ts_hdr:
            try:
                ts_val = float(ts_hdr)
            except ValueError:
                return JSONResponse({"error": "时间戳格式无效"}, status_code=400)
            if not math.isfinite(ts_val):
                return JSONResponse({"error": "时间戳格式无效"}, status_code=400)
            if abs(time.time() - ts_val) > 300:
                return JSONResponse({"error": "Webhook 请求已过期"}, status_code=403)

        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return JSONResponse({"error": "请求体必须是合法 JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "请求体必须是 JSON 对象"}, status_code=400)

        ev_ts_raw = payload.get("timestamp") if payload.get("timestamp") is not None else payload.get("time")
        if ev_ts_raw is not None and ev_ts_raw != "":
            if type(ev_ts_raw) is bool:
                return JSONResponse({"error": "事件时间字段无效"}, status_code=400)
            try:
                ev_ts = float(ev_ts_raw)
            except (TypeError, ValueError):
                return JSONResponse({"error": "事件时间字段无效"}, status_code=400)
            if not math.isfinite(ev_ts) or ev_ts <= 0:
                return JSONResponse({"error": "事件时间字段无效"}, status_code=400)

        async with ctx.manager.lock_for(bid):
            entry = await asyncio.to_thread(ctx.reg.get, bid)
            if not entry:
                raise HTTPException(status_code=404, detail="角色不存在")
            driver = ctx.manager.platforms.get(entry["platform"])
            if not driver.supports_webhook_ingress:
                return JSONResponse({"error": "该角色不是 Webhook 平台"}, status_code=400)
            if not entry["active"]:
                return JSONResponse({"error": "角色运行时未启动"}, status_code=409)

            pcfg = entry.get("platform_config_dict") or {}
            secret = str(pcfg.get("inbound_secret") or "").strip()
            if not secret:
                return JSONResponse({"error": "未配置 Webhook 入站签名密钥"}, status_code=403)

            signed_material = (f"{ts_hdr}.".encode("utf-8") + raw) if (ts_hdr and sig_hdr) else raw
            if not verify_webhook_signature(
                signed_material,
                secret=secret,
                signature_header=sig_hdr,
                auth_header=auth_hdr,
            ):
                return JSONResponse({"error": "Webhook 签名或令牌校验失败"}, status_code=401)

            try:
                return await ctx.manager.ingest_webhook_event_locked(
                    bid,
                    payload,
                    expected_config_rev=int(entry.get("config_rev") or 1),
                )
            except PermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
            except RuntimeError as exc:
                return JSONResponse({"error": str(exc)}, status_code=409)

    return router
