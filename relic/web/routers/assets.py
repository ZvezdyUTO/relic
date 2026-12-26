"""Message image preview and opt-in sticker asset routes."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from relic.platforms.onebot.sender import ALLOWED_MEDIA_KINDS, OneBotSender
from relic.providers.media import poster, save_sticker_bytes
from relic.web.deps import WebContext
from relic.web.security import MAX_IMPORT_BYTES, read_json_bounded


def build_assets_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bots/{bot_id}/message-image")
    async def message_image(bot_id: str, chat_key: str, mid: str, index: int = 0) -> Response:
        bid = bot_id.strip().lower()
        entry = ctx.reg.get(bid)
        if not entry or entry["platform"] != "onebot_v11" or not chat_key or not mid or index < 0:
            raise HTTPException(status_code=404, detail="消息图片不存在")
        epoch = ctx.manager.epoch_for(bid)
        store = ctx.get_obs(bid)._chat_repo
        # An empty question disables the vision pipeline's fallback to an earlier image.
        ref = await asyncio.to_thread(store.media_for, chat_key, mid, None, "")
        if not ref or ref[0] != mid or index >= len(ref[1]):
            raise HTTPException(status_code=404, detail="消息图片不存在")
        files = ref[1]
        kind, resource = files[index]
        if kind not in ALLOWED_MEDIA_KINDS:
            raise HTTPException(status_code=404, detail="消息图片不存在")
        headers = {"X-Image-Count": str(len(files))}
        rt = ctx.manager.runtimes.get(bid)

        async def preview(source: str) -> bytes:
            if rt and rt.bridge.connected:
                raw = await rt.sender.download(mid, kind, source)
            else:
                raw = await OneBotSender.download_url(source, http_url=entry.get("http_url") or "")
            return await asyncio.to_thread(poster, raw, max_side=1600)

        try:
            async with asyncio.timeout(15):
                try:
                    jpeg = await preview(resource)
                except Exception:
                    # A stale QQ URL may return an HTML error with HTTP 200. Refresh only
                    # the same attachment through the sender's chat-checked get_msg.
                    if not rt or not rt.bridge.connected or ctx.manager.runtimes.get(bid) is not rt:
                        raise
                    fresh = await rt.sender.lookup(chat_key, mid)
                    if len(fresh) != len(files) or fresh[index][0] != kind or fresh[index][1] == resource:
                        raise
                    jpeg = await preview(fresh[index][1])
        except Exception:
            return JSONResponse({"error": "消息图片暂不可用"}, status_code=404, headers=headers)
        if ctx.manager.epoch_for(bid) != epoch:
            raise HTTPException(status_code=404, detail="消息图片不存在")
        return Response(content=jpeg, media_type="image/jpeg", headers=headers)

    @router.get("/api/bots/{bot_id}/asset/{key}")
    async def get_asset(bot_id: str, key: str) -> Response:
        store = ctx.get_panel(bot_id.strip().lower())
        rec = await asyncio.to_thread(store.get_asset, key)
        if not rec or not rec[4]:
            raise HTTPException(status_code=404, detail="资源不存在")
        stickers_root = (store.folder / "stickers").resolve()
        full_path = (stickers_root / rec[4]).resolve()
        if stickers_root not in full_path.parents or not full_path.is_file():
            raise HTTPException(status_code=404, detail="资源不存在")
        try:
            jpeg = await asyncio.to_thread(poster, full_path.read_bytes())
        except Exception:
            raise HTTPException(status_code=404, detail="图片无法解析")
        return Response(content=jpeg, media_type="image/jpeg")

    @router.post("/api/bots/{bot_id}/sticker/upload")
    async def upload_sticker(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request, max_bytes=MAX_IMPORT_BYTES)
        epoch = ctx.manager.epoch_for(bid)
        store = ctx.get_panel(bid)
        data_b64 = body.get("data_base64")
        if not isinstance(data_b64, str) or not data_b64:
            return JSONResponse({"error": "缺少图片数据"}, status_code=400)
        if "," in data_b64 and data_b64.startswith("data:"):
            data_b64 = data_b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(data_b64, validate=True)
            asset_id, filename = await asyncio.to_thread(save_sticker_bytes, store.folder, raw)
        except Exception:
            return JSONResponse({"error": "图片格式无效或体积超过限制"}, status_code=400)
        async with ctx.manager.lock_for(bid):
            if ctx.manager.epoch_for(bid) != epoch or not ctx.reg.get(bid):
                (store.folder / "stickers" / filename).unlink(missing_ok=True)
                return JSONResponse({"error": "角色已删除或变更"}, status_code=409)
            await asyncio.to_thread(
                store.add_asset, asset_id, filename, "upload", int(time.time()), filename
            )
        return {"id": asset_id}

    return router
