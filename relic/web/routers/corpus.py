"""Corpus import, batch management, semantic enrichment, and persona memory routes."""

from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from relic.domain.models import PersonaProfile
from relic.pipeline.ingestion.extractors import (
    extract_pairs_with_stats,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
)
from relic.pipeline.ingestion.parsers import (
    DEFAULT_PARSER_REGISTRY,
    diagnose_parse_failure,
    parse_chat_log,
)
from relic.pipeline.ingestion.persona_builder import build_persona_memory
from relic.providers.openai_compat import make_openai_client
from relic.runtime.jobs import EnrichmentJob
from relic.storage.persona_repo import PersonaConflict
from relic.web.deps import WebContext
from relic.web.security import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_TEXT_BYTES,
    WEB_IMPORT_MAX_PAIRS,
    read_json_bounded,
)


_IMPORT_MODES = ("auto", "pairs", "solo")
_FILTER_REASON_LABELS = {
    "empty": "空消息",
    "len<2": "少于 2 字",
    "has_url": "含链接",
    "media_only": "图片/表情等媒体",
    "system_noise": "系统提示",
    "len>360": "超过 360 字",
    "lines>4": "超过 4 行",
    "line>180": "单行超长",
}


def _parse_import_options(body: dict[str, Any]) -> tuple[str, str, str | None]:
    raw_fmt = body.get("format", "auto")
    if not isinstance(raw_fmt, str):
        return "", "", "导入格式参数无效"
    fmt = raw_fmt.strip().lower() or "auto"
    if fmt != "auto" and fmt not in DEFAULT_PARSER_REGISTRY.known_formats():
        return "", "", f"不支持的导入格式：{fmt}"
    raw_mode = body.get("mode", "auto")
    if not isinstance(raw_mode, str):
        return "", "", "提取模式参数无效"
    mode = raw_mode.strip().lower() or "auto"
    if mode not in _IMPORT_MODES:
        return "", "", "提取模式无效，仅支持 auto、pairs 或 solo"
    return fmt, mode, None


def _build_empty_hint(
    records: list[Any],
    *,
    mode: str,
    corpus_mode: str,
    target_speaker: str,
    stats: dict[str, Any],
) -> str:
    if mode == "pairs" and is_solo_speaker_records(records):
        return "当前仅识别到单一发言人，无法组成「前文 → 原话」对话对；请将提取模式切换为「自动」或「独立原话」。"
    if target_speaker and stats.get("speaker_mismatch", 0) > 0:
        return "按当前目标发言人筛选后没有可导入的原话，可清空目标发言人或点选高频发言人重试。"
    if corpus_mode == "pairs" and stats.get("time_gap_skipped", 0) > 0:
        return "相邻发言间隔超过 10 分钟或时间倒序，未能配对；可切换为「独立原话」模式导入。"
    reasons = stats.get("filtered_reasons") or {}
    if reasons:
        top = sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:3]
        desc = "、".join(f"{_FILTER_REASON_LABELS.get(k, k)} {v} 条" for k, v in top)
        return f"解析出的消息均被质量规则过滤（{desc}），没有可导入的有效原话。"
    if corpus_mode == "pairs":
        return "未能配对出「前文 → 原话」样本；可清空目标发言人，或将提取模式切换为「独立原话」。"
    return "筛选后没有可导入的有效原话，请检查内容或调整目标发言人。"


def _extract_import_samples(
    records: list[Any],
    *,
    target_speaker: str,
    mode: str,
) -> tuple[list[tuple[str, str, str, int]], str, dict[str, Any], str]:
    limit = WEB_IMPORT_MAX_PAIRS + 1
    if mode == "solo":
        pairs_all, stats = extract_solo_entries_with_stats(
            records, target_speakers=target_speaker, max_entries=limit
        )
        corpus_mode = "solo"
    elif mode == "pairs":
        pairs_all, stats = extract_pairs_with_stats(
            records, target_speakers=target_speaker, max_pairs=limit
        )
        corpus_mode = "pairs"
    else:
        pairs_all, stats = extract_pairs_with_stats(
            records, target_speakers=target_speaker, max_pairs=limit
        )
        corpus_mode = "pairs"
        if not pairs_all and is_solo_speaker_records(records):
            pairs_all, stats = extract_solo_entries_with_stats(
                records, target_speakers=target_speaker, max_entries=limit
            )
            corpus_mode = "solo"
    empty_hint = (
        ""
        if pairs_all
        else _build_empty_hint(
            records,
            mode=mode,
            corpus_mode=corpus_mode,
            target_speaker=target_speaker,
            stats=stats,
        )
    )
    return pairs_all, corpus_mode, stats, empty_hint


def _validate_persona_edit(body: dict[str, Any]) -> None:
    if body.keys() != {"original", "summary", "style", "traits", "interests", "catchphrases"}:
        raise HTTPException(400, "请提交人物记忆的完整内容和原始版本")
    original = body["original"]
    schema = PersonaProfile().to_dict()
    if not isinstance(original, dict) or original.keys() != schema.keys() or any(
        type(original[k]) is not type(v) for k, v in schema.items()
    ):
        raise HTTPException(400, "原始人物记忆格式无效，请刷新后重试")

    def check_text(value: Any, label: str, limit: int, *, optional: bool = False) -> None:
        if not isinstance(value, str) or (not optional and not value.strip()):
            raise HTTPException(400, f"{label}须为非空文本")
        if len(value) > limit:
            raise HTTPException(400, f"{label}不能超过 {limit} 字")
        if any(c == "\x00" or "\ud800" <= c <= "\udfff" for c in value):
            raise HTTPException(400, f"{label}含无效字符")

    check_text(body["summary"], "人物概述", 1600)
    check_text(body["style"], "说话风格", 600, optional=True)
    for key, label, count, limit in (
        ("traits", "性格标签", 12, 40),
        ("interests", "兴趣话题", 16, 40),
        ("catchphrases", "常用表达", 20, 60),
    ):
        items = body[key]
        if not isinstance(items, list) or len(items) > count:
            raise HTTPException(400, f"{label}须为列表，最多 {count} 项")
        for item in items:
            check_text(item, f"每项{label}", limit)


def build_corpus_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bots/{bot_id}/persona-memory")
    async def get_persona_memory(bot_id: str) -> dict[str, Any]:
        store = ctx.get_panel(bot_id.strip().lower())
        return await asyncio.to_thread(store.get_persona_memory)

    @router.put("/api/bots/{bot_id}/persona-memory")
    async def edit_persona_memory(bot_id: str, request: Request) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        epoch = ctx.manager.epoch_for(bid)
        body = await read_json_bounded(request)
        _validate_persona_edit(body)

        def ensure_current() -> bool:
            if ctx.manager.epoch_for(bid) != epoch or not ctx.reg.get(bid):
                raise HTTPException(409, "角色已删除或变更，请刷新后重试")
            return True

        async with ctx.manager.lock_for(bid):
            if not await asyncio.to_thread(ctx.reg.get, bid):
                raise HTTPException(404, "角色不存在")
            if any(not task.done() for task in ctx.manager.persona_tasks.get(bid, ())):
                raise HTTPException(409, "人物记忆正在提炼，请等提炼完成后再保存")
            store = await asyncio.to_thread(ctx.get_panel, bid)
            try:
                saved = await asyncio.to_thread(store.save_persona_memory, **body, should_save=ensure_current)
            except PersonaConflict as exc:
                raise HTTPException(409, str(exc)) from None
        return {"persona_memory": saved}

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
        fmt, mode, opt_err = _parse_import_options(body)
        if opt_err:
            return JSONResponse({"error": opt_err}, status_code=400)
        filename = str(body.get("filename") or "")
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
            return JSONResponse(
                {"error": diagnose_parse_failure(content, fmt, filename)},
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
        pairs_all, corpus_mode, stats, empty_hint = await asyncio.to_thread(
            _extract_import_samples, records, target_speaker=target_speaker, mode=mode
        )
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        return {
            "format": detected,
            "mode": mode,
            "corpus_mode": corpus_mode,
            "record_count": len(records),
            "pair_count": len(pairs),
            "truncated": truncated,
            "max_web_pairs": WEB_IMPORT_MAX_PAIRS,
            "speakers": top_speakers,
            "sample_pairs": [
                {"trigger": t, "reply": r, "speaker": sp} for t, r, sp, _ in pairs[:12]
            ],
            "stats": {
                "filtered_total": stats.get("filtered_total", 0),
                "filtered_reasons": stats.get("filtered_reasons", {}),
                "duplicate_count": stats.get("duplicate_count", 0),
                "speaker_mismatch": stats.get("speaker_mismatch", 0),
                "time_gap_skipped": stats.get("time_gap_skipped", 0),
            },
            "empty_hint": empty_hint,
        }

    @router.post("/api/bots/{bot_id}/import/apply")
    async def import_apply(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request, max_bytes=MAX_IMPORT_BYTES)
        epoch = ctx.manager.epoch_for(bid)
        store = ctx.get_panel(bid)
        content = body.get("content", "")
        fmt, mode, opt_err = _parse_import_options(body)
        if opt_err:
            return JSONResponse({"error": opt_err}, status_code=400)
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
            return JSONResponse(
                {"error": diagnose_parse_failure(content, fmt, filename)}, status_code=400
            )
        pairs_all, corpus_mode, _stats, empty_hint = await asyncio.to_thread(
            _extract_import_samples, records, target_speaker=target_speaker, mode=mode
        )
        truncated = len(pairs_all) > WEB_IMPORT_MAX_PAIRS
        pairs = pairs_all[:WEB_IMPORT_MAX_PAIRS]
        if not pairs:
            return JSONResponse({"error": empty_hint}, status_code=400)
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
            "mode": mode,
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
