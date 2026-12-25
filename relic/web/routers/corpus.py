"""Corpus import, batch management, semantic enrichment, and persona memory routes."""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from relic.pipeline.ingestion.extractors import (
    extract_pairs,
    extract_solo_entries,
    is_solo_speaker_records,
)
from relic.pipeline.ingestion.parsers import parse_chat_log
from relic.pipeline.ingestion.persona_builder import build_persona_memory
from relic.providers.openai_compat import make_openai_client
from relic.runtime.jobs import EnrichmentJob
from relic.web.deps import WebContext
from relic.web.security import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_TEXT_BYTES,
    WEB_IMPORT_MAX_PAIRS,
    read_json_bounded,
)


def build_corpus_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bots/{bot_id}/persona-memory")
    async def get_persona_memory(bot_id: str) -> dict[str, Any]:
        store = ctx.get_panel(bot_id.strip().lower())
        return await asyncio.to_thread(store.get_persona_memory)

    @router.post("/api/bots/{bot_id}/persona-memory/build")
    async def build_persona_memory_api(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        try:
            sample_limit = min(max(int(body.get("sample_limit") or 480), 40), 800)
        except (TypeError, ValueError):
            return JSONResponse({"error": "抽样条数无效"}, status_code=400)

        async with ctx.manager.lock_for(bid):
            if not ctx.reg.get(bid):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = ctx.get_panel(bid)
            cfg = ctx.reg.get_api_config()
            if not (cfg["base_url"] and cfg["api_key"] and cfg["chat_model"]):
                return JSONResponse(
                    {"error": "请先配置 API 地址、密钥和对话模型"}, status_code=400
                )

            epoch = ctx.manager.epoch_for(bid)

            async def _build() -> dict[str, Any]:
                client = make_openai_client(cfg["api_key"], cfg["base_url"], timeout=45)
                try:
                    return await build_persona_memory(
                        store,
                        client,
                        cfg["chat_model"],
                        sample_limit=sample_limit,
                        should_save=lambda: ctx.manager.epoch_for(bid) == epoch
                        and bool(ctx.reg.get(bid)),
                    )
                finally:
                    await client.close()

            task = asyncio.create_task(_build())
            ctx.manager.register_persona_task(bid, task)

        try:
            mem = await task
            return {"ok": True, "persona_memory": mem}
        except asyncio.CancelledError:
            return JSONResponse({"error": "角色已删除或任务已取消"}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse(
                {"error": f"生成人物记忆失败：{type(exc).__name__}"}, status_code=502
            )

    @router.post("/api/bots/{bot_id}/import/preview")
    async def import_preview(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request, max_bytes=MAX_IMPORT_BYTES)
        ctx.get_panel(bid)
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        filename = str(body.get("filename") or "")
        target_speaker = str(body.get("target_speaker") or "")
        if not isinstance(content, str) or not content.strip():
            return JSONResponse({"error": "请先粘贴聊天记录或选择文件"}, status_code=400)
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return JSONResponse(
                {"error": "网页单次导入文本上限 10MB，更大文件请使用 ./start import"},
                status_code=413,
            )
        detected, records = await asyncio.to_thread(parse_chat_log, content, fmt, filename)
        if not records:
            return JSONResponse(
                {"error": "未能识别到有效聊天记录，请确认格式为导出 TXT / JSON / JSONL / CSV"},
                status_code=400,
            )
        speaker_counts = Counter((r.speaker, r.user_id) for r in records)
        top_speakers = [
            {
                "label": f"{name} ({uid})" if uid else name,
                "name": name,
                "user_id": uid,
                "count": cnt,
            }
            for (name, uid), cnt in speaker_counts.most_common(15)
        ]
        pairs_all = extract_pairs(
            records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1
        )
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        return {
            "format": detected,
            "corpus_mode": corpus_mode,
            "record_count": len(records),
            "pair_count": len(pairs),
            "truncated": truncated,
            "max_web_pairs": WEB_IMPORT_MAX_PAIRS,
            "speakers": top_speakers,
            "sample_pairs": [
                {"trigger": t, "reply": r, "speaker": sp} for t, r, sp, _ in pairs[:12]
            ],
        }

    @router.post("/api/bots/{bot_id}/import/apply")
    async def import_apply(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request, max_bytes=MAX_IMPORT_BYTES)
        epoch = ctx.manager.epoch_for(bid)
        store = ctx.get_panel(bid)
        content = body.get("content", "")
        fmt = body.get("format", "auto")
        if not isinstance(fmt, str):
            return JSONResponse({"error": "导入格式参数无效"}, status_code=400)
        filename = str(body.get("filename") or "聊天记录")
        target_speaker = str(body.get("target_speaker") or "").strip()
        if not isinstance(content, str) or not content.strip():
            return JSONResponse({"error": "请先粘贴聊天记录或选择文件"}, status_code=400)
        if len(content.encode("utf-8")) > MAX_IMPORT_TEXT_BYTES:
            return JSONResponse(
                {"error": "网页单次导入文本上限 10MB，更大文件请使用 ./start import"},
                status_code=413,
            )
        detected, records = await asyncio.to_thread(parse_chat_log, content, fmt, filename)
        if not records:
            return JSONResponse({"error": "未解析出有效聊天记录"}, status_code=400)
        pairs_all = extract_pairs(
            records, target_speakers=target_speaker, max_pairs=WEB_IMPORT_MAX_PAIRS + 1
        )
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all = extract_solo_entries(
                records, target_speakers=target_speaker, max_entries=WEB_IMPORT_MAX_PAIRS + 1
            )
            corpus_mode = "solo"
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        if not pairs:
            return JSONResponse(
                {"error": "筛选后没有可导入的有效原话（可清空目标发言人或检查内容）"},
                status_code=400,
            )
        batch_name = Path(filename).name[:60] if filename else "手动粘贴"
        async with ctx.manager.lock_for(bid):
            if ctx.manager.epoch_for(bid) != epoch or not ctx.reg.get(bid):
                return JSONResponse({"error": "角色已删除或变更，导入已取消"}, status_code=409)
            batch_id, pairs_added = await asyncio.to_thread(
                store.apply_import_atomic, batch_name, detected, pairs, target_speaker
            )
            corpus_summary = await asyncio.to_thread(store.list_batches)
        return {
            "ok": True,
            "format": detected,
            "corpus_mode": corpus_mode,
            "batch_id": batch_id,
            "pairs_added": pairs_added,
            "truncated": truncated,
            "max_web_pairs": WEB_IMPORT_MAX_PAIRS,
            "corpus": corpus_summary,
        }

    @router.post("/api/bots/{bot_id}/corpus/delete")
    async def delete_corpus_batch(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        batch_id = body.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            return JSONResponse({"error": "缺少批次 ID"}, status_code=400)
        async with ctx.manager.lock_for(bid):
            if not ctx.reg.get(bid):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = ctx.get_panel(bid)
            if not await asyncio.to_thread(store.delete_batch, batch_id):
                return JSONResponse({"error": "未找到该导入批次"}, status_code=404)
            return {"ok": True, "corpus": await asyncio.to_thread(store.list_batches)}

    @router.get("/api/bots/{bot_id}/corpus/enrich")
    async def get_enrichment(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        store = ctx.get_panel(bid)
        return await asyncio.to_thread(ctx.enrichment_payload, bid, store)

    @router.post("/api/bots/{bot_id}/corpus/enrich/auto")
    async def set_auto_cards(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            return JSONResponse({"error": "自动标注设置无效"}, status_code=400)
        async with ctx.manager.lock_for(bid):
            if not ctx.reg.get(bid):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = ctx.get_panel(bid)
            await asyncio.to_thread(ctx.reg.set_auto_cards, bid, enabled)
            job = ctx.manager.enrichment_jobs.get(bid)
            if not enabled and job and job.auto_id is not None and job.running:
                job.cancel()
            return {"ok": True, **(await asyncio.to_thread(ctx.enrichment_payload, bid, store))}

    @router.post("/api/bots/{bot_id}/corpus/enrich")
    async def start_enrichment(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        cards, vectors = body.get("do_cards", False), body.get("do_vectors", False)
        batch_id, limit = body.get("batch_id", ""), body.get("limit", 200)
        if type(cards) is not bool or type(vectors) is not bool or not (cards or vectors):
            return JSONResponse({"error": "请选择语义卡片或向量增强"}, status_code=400)
        if type(limit) is not int or not 1 <= limit <= WEB_IMPORT_MAX_PAIRS:
            return JSONResponse({"error": "单次增强条数需为 1–20000 的整数"}, status_code=400)
        if not isinstance(batch_id, str):
            return JSONResponse({"error": "批次 ID 格式有误"}, status_code=400)

        async with ctx.manager.lock_for(bid):
            if not ctx.reg.get(bid):
                raise HTTPException(status_code=404, detail="角色不存在")
            store = ctx.get_panel(bid)
            cfg = ctx.reg.get_api_config()
            if (
                not (cfg["base_url"] and cfg["api_key"])
                or (cards and not cfg["chat_model"])
                or (vectors and not cfg["embedding_model"])
            ):
                return JSONResponse(
                    {"error": "请先配置 API 地址、密钥和所需的对话或向量模型"},
                    status_code=400,
                )
            if batch_id:
                batches = (await asyncio.to_thread(store.list_batches))["batches"]
                if not any(b["id"] == batch_id for b in batches):
                    return JSONResponse({"error": "未找到该导入批次"}, status_code=404)
            existing = ctx.manager.enrichment_jobs.get(bid)
            if existing and existing.running:
                return JSONResponse({"error": "该角色正在增强语料"}, status_code=409)
            job = ctx.manager.enrichment_jobs[bid] = EnrichmentJob()
            epoch = ctx.manager.epoch_for(bid)
            job.start(
                store,
                cfg,
                dict(do_cards=cards, do_vectors=vectors, batch_id=batch_id, limit=limit),
                should_save=lambda ep=epoch, b=bid: ctx.manager.epoch_for(b) == ep
                and bool(ctx.reg.get(b)),
            )
            return {"ok": True, **(await asyncio.to_thread(ctx.enrichment_payload, bid, store))}

    @router.post("/api/bots/{bot_id}/corpus/enrich/stop")
    async def stop_enrichment(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        async with ctx.manager.lock_for(bid):
            job = ctx.manager.enrichment_jobs.get(bid)
            if job and job.running:
                job.cancel()
            if not ctx.reg.get(bid):
                return {
                    "ok": True,
                    "running": False,
                    "total": 0,
                    "cards_done": 0,
                    "vectors_done": 0,
                    "last_error": "",
                }
            return {
                "ok": True,
                **(await asyncio.to_thread(ctx.enrichment_payload, bid, ctx.get_panel(bid))),
            }

    return router
