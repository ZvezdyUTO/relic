"""Pluggable hybrid retrieval service orchestrating routes, RRF, quality multipliers, MMR, and PostRerankers."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any, Sequence

from relic.domain.models import BOT_SPEAKER, COOLDOWN_SECONDS
from relic.domain.pipeline import RecallReport, RetrievalPlan, TurnContext
from relic.domain.ports import PostReranker, RecallRoute
from relic.pipeline.ingestion.enrichment import vector_model_key
from relic.pipeline.ingestion.text_utils import clean_text, strip_leading_bot_mention
from relic.pipeline.retrieval.diversifier import diversify_candidates
from relic.pipeline.retrieval.fusion import rrf_fuse
from relic.pipeline.retrieval.quality import (
    ACT_PATTERNS,
    CANDIDATE_LIMIT,
    RRF_K,
    local_quality_multiplier,
)
from relic.pipeline.retrieval.routes import (
    RecallQueryContext,
    RecallRouteRegistry,
    build_default_route_registry,
)
from relic.storage.chat_state_repo import CONTEXT_LIMIT


class RetrievalPipeline:
    """Executes all registered RecallRoutes concurrently, fuses via RRF, applies MMR, and runs optional PostRerankers."""

    def __init__(
        self,
        route_registry: RecallRouteRegistry | None = None,
        rerankers: list[PostReranker] | None = None,
        *,
        route_timeout: float = 6.0,
        reranker_timeout: float = 5.0,
    ) -> None:
        self.route_registry = route_registry or build_default_route_registry()
        self.rerankers: list[PostReranker] = list(rerankers or [])
        self.route_timeout = route_timeout
        self.reranker_timeout = reranker_timeout

    def register_route(self, route: RecallRoute, *, replace: bool = False) -> None:
        self.route_registry.register(route, replace=replace)

    def add_reranker(self, reranker: PostReranker) -> None:
        self.rerankers.append(reranker)

    async def hybrid_recall(
        self,
        panel: Any,
        query: str,
        *,
        queries: Sequence[str] = (),
        mood: str = "",
        response_act: Sequence[str] = (),
        previous: str = "",
        quoted_text: str = "",
        usage: dict[str, dict[str, int]] | None = None,
        client: Any = None,
        embedding_model: str = "",
        vector_key: str = "",
        meta: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        usage_map = usage if usage is not None else await asyncio.to_thread(panel.get_usage_map)
        meta_out = meta if meta is not None else {}
        target_acts = tuple(response_act or ())
        qctx = RecallQueryContext(
            panel=panel,
            query=query,
            queries=tuple(queries or ()),
            mood=mood,
            response_act=target_acts,
            previous=previous,
            quoted_text=quoted_text,
            usage=usage_map,
            client=client,
            embedding_model=embedding_model,
            vector_key=vector_key or embedding_model,
        )

        routes = self.route_registry.routes()
        route_errors: dict[str, str] = {}

        async def _timed(r: RecallRoute) -> tuple[str, float, list[tuple[int, float]], int]:
            t0 = time.monotonic()
            try:
                raw_res = await asyncio.wait_for(r.recall(qctx), timeout=self.route_timeout)
                res: list[tuple[int, float]] = [
                    (int(cid), float(sc))
                    for cid, sc in (raw_res or [])
                    if isinstance(cid, int) and isinstance(sc, (int, float))
                ]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                err_name = "TimeoutError" if isinstance(exc, TimeoutError) else type(exc).__name__
                route_errors[r.route_id] = err_name
                res = []
            ms = int((time.monotonic() - t0) * 1000)
            return r.route_id, r.default_weight, res, ms

        results = await asyncio.gather(*(_timed(r) for r in routes))
        by_route: dict[str, dict[int, float]] = {}
        weights: dict[str, float] = {}
        latencies: dict[str, int] = {}
        for rid, default_w, pairs, ms in results:
            dedup_pairs: dict[int, float] = {}
            for cid, sc in pairs:
                if cid not in dedup_pairs or sc > dedup_pairs[cid]:
                    dedup_pairs[cid] = sc
            by_route[rid] = dedup_pairs
            weights[rid] = default_w
            latencies[rid] = ms

        if "raw" in weights:
            weights["raw"] = 0.35 if by_route.get("hyde") else 1.0

        rankings = [(weights[rid], by_route[rid]) for rid in by_route]
        fused = rrf_fuse(rankings)
        items = await asyncio.to_thread(panel.corpus_items, fused)

        hyde = by_route.get("hyde", {})
        raw = by_route.get("raw", {})
        act = by_route.get("act", {})
        cosine = by_route.get("vector", {})
        explore = by_route.get("exploration", {})

        route_counts = {rid: len(hits) for rid, hits in by_route.items()}
        for std in ("hyde", "act", "vector", "raw", "exploration"):
            route_counts.setdefault(std, 0)
        route_counts["lexical"] = len(set(hyde) | set(raw))

        meta_out["routes"] = route_counts
        meta_out["route_latencies_ms"] = latencies
        meta_out["route_count"] = sum(
            1 for rid, cnt in route_counts.items() if rid != "lexical" and cnt > 0
        )
        meta_out["recalled"] = len(items)
        if route_errors:
            meta_out["route_errors"] = dict(route_errors)
        if "vector_error" in qctx.errors:
            meta_out["vector_error"] = qctx.errors["vector_error"]

        known_std = {"hyde", "raw", "act", "vector", "exploration"}
        custom_ids = [rid for rid in by_route if rid not in known_std]

        pool: list[dict[str, Any]] = []
        for cid, score in fused.items():
            if cid not in items:
                continue
            item = items[cid]
            similarity = cosine.get(cid, 0.0)
            custom_max = max((by_route[rid].get(cid, 0.0) for rid in custom_ids), default=0.0)
            lex_conf = max(hyde.get(cid, 0.0), raw.get(cid, 0.0), custom_max)
            confidence = max(lex_conf, similarity if similarity >= 0.45 else 0.0)
            qmult = local_quality_multiplier(item, target_acts=target_acts)

            custom_tag = next((rid for rid in custom_ids if cid in by_route[rid]), "")
            if cid in act and cid not in hyde and cid not in raw:
                route_tag = "act"
            elif cid in hyde:
                route_tag = "hyde"
            elif custom_tag and cid not in raw:
                route_tag = custom_tag
            elif cid in raw:
                route_tag = "raw"
            elif cid in cosine:
                route_tag = "vector"
            elif cid in explore:
                route_tag = "exploration"
            else:
                route_tag = custom_tag or "raw"

            brief = cid in act and len(item["reply"]) <= 5
            wording = item["reply"].strip(" ，。！？!?~～")
            whole_act = brief and len(wording) >= 2 and any(
                ACT_PATTERNS[a].fullmatch(wording) for a in target_acts if a in ACT_PATTERNS
            )
            pool.append(
                dict(
                    item,
                    rrf_score=score,
                    confidence=confidence,
                    cosine=similarity,
                    route_tag=route_tag,
                    brief_act=brief,
                    whole_act=whole_act,
                    score=score * (RRF_K + 1) * (0.25 + min(3.0, confidence)) * qmult,
                )
            )
        return pool

    async def recall_for_turn(
        self,
        panel: Any,
        ctx: TurnContext,
        plan: RetrievalPlan,
        *,
        embedding_client: Any = None,
        embedding_model: str = "",
        embedding_base_url: str = "",
        has_chat_model: bool = False,
        top_k: int = CANDIDATE_LIMIT,
        exclude_current: bool = False,
    ) -> RecallReport:
        t0 = time.monotonic()
        report = RecallReport(context_count=min(len(ctx.rows), CONTEXT_LIMIT))
        if not panel or not ctx.rows or not await asyncio.to_thread(panel.has_corpus):
            report.elapsed_ms = int((time.monotonic() - t0) * 1000)
            return report

        query = strip_leading_bot_mention(ctx.rows[-1][2], ctx.bot_name)
        quoted_text = (
            strip_leading_bot_mention(ctx.quoted_message[1], ctx.bot_name)
            if (ctx.quoted_message and ctx.quoted_message[1])
            else ""
        )
        previous = (
            strip_leading_bot_mention(ctx.rows[-2][2], ctx.bot_name)
            if len(ctx.rows) > 1
            else ""
        )
        vkey = vector_model_key(embedding_base_url, embedding_model) if embedding_model else ""
        usage = await asyncio.to_thread(panel.get_usage_map, ctx.chat_key)

        meta_capture: dict[str, Any] = {}
        pool = await self.hybrid_recall(
            panel,
            query,
            queries=plan.queries,
            mood=plan.mood,
            response_act=plan.response_act,
            previous=previous,
            quoted_text=quoted_text,
            usage=usage,
            client=embedding_client,
            embedding_model=embedding_model,
            vector_key=vkey,
            meta=meta_capture,
        )

        now = time.time()
        cooling = {
            key for key, info in usage.items() if now - info["last_used_ts"] < COOLDOWN_SECONDS
        }
        ages = ctx.timing[0] if ctx.timing else {}
        recent = [
            t
            for mid, who, t in ctx.rows[-8:]
            if who == BOT_SPEAKER and (ages.get(mid, 0) < COOLDOWN_SECONDS)
        ]
        exclude = {clean_text(query)} if (exclude_current and query) else ()
        hits = await asyncio.to_thread(
            diversify_candidates,
            pool,
            usage,
            now=now,
            top_k=top_k,
            recent=recent,
            exclude=exclude,
            query=query,
            penalize_echo=has_chat_model,
            meta=meta_capture,
        )

        reranker_errors: dict[str, str] = {}
        if hits and self.rerankers:
            # Deep-copy canonical corpus snapshots so in-place dict/list mutation by plugins cannot tamper with original text!
            canonical: dict[Any, dict[str, Any]] = {
                h["id"]: copy.deepcopy(h) for h in hits if isinstance(h, dict) and "id" in h
            }
            for reranker in self.rerankers:
                if not hits:
                    break
                rname = getattr(reranker, "name", type(reranker).__name__)
                try:
                    plugin_input = [copy.deepcopy(h) for h in hits]
                    reranked = await asyncio.wait_for(
                        reranker.rerank(query, plugin_input, top_k=top_k),
                        timeout=self.reranker_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    reranker_errors[str(rname)] = (
                        "TimeoutError" if isinstance(exc, TimeoutError) else type(exc).__name__
                    )
                    continue
                if not isinstance(reranked, list):
                    reranker_errors[str(rname)] = "InvalidReturnType"
                    continue
                sanitized: list[dict[str, Any]] = []
                seen_ids: set[Any] = set()
                for cand in reranked:
                    if isinstance(cand, dict):
                        cid = cand.get("id")
                    elif isinstance(cand, (tuple, list)) and len(cand) >= 1:
                        cid = cand[0]
                    else:
                        cid = cand
                    if cid in canonical and cid not in seen_ids:
                        seen_ids.add(cid)
                        sanitized.append(copy.deepcopy(canonical[cid]))
                        if len(sanitized) >= top_k:
                            break
                if sanitized:
                    hits = sanitized

        report.candidates = hits
        report.routes = meta_capture.get("routes", report.routes)
        report.route_latencies_ms = meta_capture.get("route_latencies_ms", {})
        report.route_count = int(meta_capture.get("route_count", 0))
        report.recalled = int(meta_capture.get("recalled", 0))
        report.cooldown_filtered = int(meta_capture.get("cooldown_filtered", 0))
        report.fresh_count = int(meta_capture.get("fresh_count", 0))
        report.candidate_count = len(hits)
        report.cooling_hashes = cooling
        report.vector_error = str(meta_capture.get("vector_error") or "")
        report.route_errors = dict(meta_capture.get("route_errors") or {})
        report.reranker_errors = reranker_errors
        report.elapsed_ms = int((time.monotonic() - t0) * 1000)
        return report


DEFAULT_RETRIEVAL_PIPELINE = RetrievalPipeline()


async def hybrid_recall(panel: Any, query: str, **kwargs: Any) -> list[dict[str, Any]]:
    return await DEFAULT_RETRIEVAL_PIPELINE.hybrid_recall(panel, query, **kwargs)
