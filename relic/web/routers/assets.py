"""Opt-in sticker asset thumbnail and upload routes."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from relic.providers.media import poster, save_sticker_bytes
from relic.web.deps import WebContext
from relic.web.security import MAX_IMPORT_BYTES, read_json_bounded


def build_assets_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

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
