"""Pluggable RecallRoute implementations and RecallRouteRegistry."""

from __future__ import annotations

import asyncio
import heapq
import math
import random
import time
from array import array
from dataclasses import dataclass, field
from typing import Any

from relic.domain.models import COOLDOWN_SECONDS, text_digest
from relic.domain.ports import RecallRoute
from relic.pipeline.ingestion.text_utils import tokenize_terms
from relic.pipeline.retrieval.quality import (
    ACT_PATTERNS,
    EXPRESSIVE_RE,
    detect_response_acts,
    is_universal_act_candidate,
)
from relic.providers.openai_compat import embed_text

try:
    import numpy as np
except ImportError:
    np = None


@dataclass(slots=True)
class RecallQueryContext:
    """Shared context passed to every registered RecallRoute."""

    panel: Any
    query: str
    queries: tuple[str, ...] = ()
    mood: str = ""
    response_act: tuple[str, ...] = ()
    previous: str = ""
    quoted_text: str = ""
    usage: dict[str, dict[str, int]] = field(default_factory=dict)
    client: Any = None
    embedding_model: str = ""
    vector_key: str = ""
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def terms(self) -> set[str]:
        return set(tokenize_terms(" ".join([self.mood, self.query, self.quoted_text, *self.queries])))


def vector_top_scan(panel: Any, model: str, query_vec: Any, limit: int = 320) -> list[tuple[int, float]]:
    """Stream the full matching index in bounded chunks. Stored vectors are unit length."""
    best: list[tuple[float, int]] = []
    dim = len(query_vec)
    with panel.db() as db:
        cursor = db.execute(
            """SELECT corpus_id, vec FROM corpus_vectors
               WHERE model=? AND dim=? AND length(vec)=?""",
            (model, dim, 4 * dim),
        )
        while batch := cursor.fetchmany(512):
            if np is None:
                scores: Any = (
                    sum(x * y for x, y in zip(query_vec, array("f", blob))) for _, blob in batch
                )
            else:
                matrix = np.frombuffer(b"".join(blob for _, blob in batch), dtype=np.float32)
                scores = np.einsum("ij,j->i", matrix.reshape(-1, dim), np.asarray(query_vec))
            for (cid, _), score in zip(batch, scores):
                if math.isfinite(score):
                    entry = (float(score), int(cid))
                    if len(best) < limit:
                        heapq.heappush(best, entry)
                    elif entry > best[0]:
                        heapq.heapreplace(best, entry)
    return [(cid, score) for score, cid in sorted(best, reverse=True)]


class HydeLexicalRoute:
    route_id = "hyde"
    default_weight = 1.0

    async def recall(self, ctx: RecallQueryContext) -> list[tuple[int, float]]:
        if not ctx.queries:
            return []

        def _run() -> list[tuple[int, float]]:
            hyde: dict[int, float] = {}
            for q in ctx.queries:
                for item in ctx.panel.search_corpus(q, top_k=320):
                    cid = int(item["id"])
                    sc = float(item["score"])
                    if cid not in hyde or sc > hyde[cid]:
                        hyde[cid] = sc
            return sorted(hyde.items(), key=lambda p: -p[1])[:400]

        return await asyncio.to_thread(_run)


class RawQuoteRoute:
    route_id = "raw"
    default_weight = 0.35

    async def recall(self, ctx: RecallQueryContext) -> list[tuple[int, float]]:
        def _run() -> list[tuple[int, float]]:
            raw: dict[int, float] = {}
            raw_inputs: list[tuple[str, float]] = [(ctx.query, 1.0)]
            if ctx.quoted_text:
                raw_inputs.append((ctx.quoted_text, 0.40))
            if ctx.previous and ctx.previous != ctx.quoted_text and len(ctx.query) < 6:
                raw_inputs.append((ctx.previous, 0.45))
            for text, weight in raw_inputs:
                if not text:
                    continue
                for item in ctx.panel.search_corpus(text, top_k=320):
                    cid = int(item["id"])
                    sc = float(item["score"]) * weight
                    if cid not in raw or sc > raw[cid]:
                        raw[cid] = sc
            return sorted(raw.items(), key=lambda p: -p[1])[:320]

        return await asyncio.to_thread(_run)


class SemanticVectorRoute:
    route_id = "vector"
    default_weight = 0.90

    async def recall(self, ctx: RecallQueryContext) -> list[tuple[int, float]]:
        vkey = ctx.vector_key or ctx.embedding_model
        if not (ctx.client and ctx.embedding_model and vkey):
            return []
        if not await asyncio.to_thread(ctx.panel.has_vectors, vkey):
            return []
        try:
            ctx_parts = list(
                dict.fromkeys(
                    filter(None, (ctx.quoted_text[:220], ctx.previous[:220], ctx.query))
                )
            )
            vec = await embed_text(ctx.client, ctx.embedding_model, "\n".join(ctx_parts))
            return await asyncio.to_thread(vector_top_scan, ctx.panel, vkey, vec)
        except Exception as exc:
            ctx.errors["vector_error"] = type(exc).__name__
            return []


class ActBucketRoute:
    route_id = "act"
    default_weight = 0.85

    def __init__(self, limit: int = 288) -> None:
        self.limit = limit

    async def recall(self, ctx: RecallQueryContext) -> list[tuple[int, float]]:
        if not ctx.response_act or not hasattr(ctx.panel, "get_all_corpus_light"):
            return []

        def _run() -> list[tuple[int, float]]:
            now = time.time()
            wanted = [a for a in ctx.response_act if a in ACT_PATTERNS]
            if not wanted:
                return []
            rows = ctx.panel.get_all_corpus_light()
            if not rows:
                return []
            scored: list[tuple[float, int]] = []
            for cid, _trig, rep, has_burst in rows:
                if len(rep) != 2 and not is_universal_act_candidate(rep, has_burst):
                    continue
                stats = ctx.usage.get(text_digest(rep))
                if stats and now - stats["last_used_ts"] < COOLDOWN_SECONDS:
                    continue
                acts = detect_response_acts(rep)
                if not acts:
                    continue
                primary_hit = int(wanted[0] in acts)
                sec_hits = sum(1 for a in wanted[1:] if a in acts)
                if not primary_hit and not sec_hits:
                    continue
                count = stats["use_count"] if stats else 0
                expressive = int(bool(EXPRESSIVE_RE.search(rep)))
                score = (
                    primary_hit * 2.5
                    + sec_hits * 1.4
                    + expressive * 0.8
                    + (0.6 if has_burst else 0.0)
                )
                if len(rep) <= 4:
                    score += 1.5
                score = (score / (1 + 0.7 * count)) + random.random() * 0.9
                scored.append((score, int(cid)))
            scored.sort(reverse=True)
            return [(cid, sc) for sc, cid in scored[: self.limit]]

        return await asyncio.to_thread(_run)


class ExplorationRoute:
    route_id = "exploration"
    default_weight = 0.10

    def __init__(self, limit: int = 12) -> None:
        self.limit = limit

    async def recall(self, ctx: RecallQueryContext) -> list[tuple[int, float]]:
        terms = ctx.terms
        target_acts = ctx.response_act
        if not terms and not target_acts:
            return []

        def _run() -> list[tuple[int, float]]:
            with ctx.panel.db() as db:
                lo = db.execute("SELECT MIN(id) FROM corpus").fetchone()[0]
                if lo is None:
                    return []
                hi = db.execute("SELECT MAX(id) FROM corpus").fetchone()[0]
                start = random.randint(int(lo), int(hi))
                ids: list[int] = []
                if terms:
                    marks = ",".join("?" for _ in terms)
                    ids = [
                        int(cid)
                        for cid, in db.execute(
                            f"""SELECT DISTINCT t.corpus_id FROM corpus_terms t
                                JOIN corpus_cards k ON k.corpus_id=t.corpus_id
                                WHERE t.term IN ({marks}) LIMIT 120""",
                            tuple(terms),
                        ).fetchall()
                    ]
                ids.extend(
                    int(cid)
                    for cid, in db.execute(
                        "SELECT id FROM corpus WHERE id>=? LIMIT 100", (start,)
                    ).fetchall()
                )
                if len(ids) < 100:
                    ids.extend(
                        int(cid)
                        for cid, in db.execute("SELECT id FROM corpus LIMIT 100").fetchall()
                    )
            candidates: list[tuple[int, int, float, int]] = []
            for cid, item in ctx.panel.corpus_items(set(ids)).items():
                rep = (item.get("reply") or "").strip()
                if not is_universal_act_candidate(rep, bool(item.get("burst"))):
                    continue
                tags = set(tokenize_terms(" ".join(item["emotions"] + item["topics"])))
                overlap = len(tags & terms)
                acts = detect_response_acts(rep)
                act_hit = int(bool(target_acts) and any(a in target_acts for a in acts))
                count = ctx.usage.get(text_digest(rep), {}).get("use_count", 0)
                if overlap or act_hit:
                    candidates.append((overlap * 2 + act_hit * 2, -count, random.random(), int(cid)))
            ranked = sorted(candidates, reverse=True)[: self.limit]
            return [(cid, float(sig)) for sig, _, _, cid in ranked]

        return await asyncio.to_thread(_run)


class RecallRouteRegistry:
    """Extensible registry of hybrid recall routes."""

    def __init__(self) -> None:
        self._routes: dict[str, RecallRoute] = {}

    def register(self, route: RecallRoute, *, replace: bool = False) -> None:
        rid = str(route.route_id or "").strip()
        if not rid:
            raise ValueError("RecallRoute.route_id cannot be empty")
        if rid in self._routes and not replace:
            raise ValueError(f"RecallRoute {rid!r} is already registered (pass replace=True to override)")
        self._routes[rid] = route

    def unregister(self, route_id: str) -> None:
        self._routes.pop(route_id, None)

    def routes(self) -> list[RecallRoute]:
        return list(self._routes.values())


def build_default_route_registry() -> RecallRouteRegistry:
    reg = RecallRouteRegistry()
    reg.register(HydeLexicalRoute())
    reg.register(ActBucketRoute())
    reg.register(SemanticVectorRoute())
    reg.register(RawQuoteRoute())
    reg.register(ExplorationRoute())
    return reg
