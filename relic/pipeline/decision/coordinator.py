"""DecisionCoordinator & CharacterEngine driving the full-corpus select-only decision pipeline."""

from __future__ import annotations

import asyncio
import copy
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from relic.domain.models import text_digest
from relic.domain.pipeline import (
    CatalogSummary,
    CriticReport,
    DraftDecision,
    RecallReport,
    RetrievalPlan,
    TurnContext,
)
from relic.domain.ports import ReplyCritic, ReplySelector, RetrievalPlanner
from relic.domain.settings import effective_chat_model_override
from relic.observability.bus import ModelMonitorBus
from relic.observability.tracer import TurnTraceBuilder
from relic.pipeline.decision.catalog import (
    CorpusCatalog,
    StickerCatalog,
    build_catalog_from_hits,
    build_corpus_catalog,
    build_sticker_catalog,
    fit_catalog_to_budget,
    max_corpus_chars_budget,
)
from relic.pipeline.decision.direct_ai import DirectAISelector, rebuild_trusted_ai_action
from relic.pipeline.decision.prompting import MAX_AVOID_PROMPT_LINES
from relic.pipeline.decision.selector import FullCorpusSelector, SILENT_ACTION, make_reply_action
from relic.pipeline.ingestion.text_utils import strip_leading_bot_mention
from relic.pipeline.retrieval.quality import CANDIDATE_LIMIT
from relic.pipeline.retrieval.service import DEFAULT_RETRIEVAL_PIPELINE, RetrievalPipeline
from relic.providers.acp_pool import AcpHarnessPool
from relic.providers.gateway import OpenAICompatGateway, QuotaCircuitBreaker


@dataclass(slots=True)
class PreparedTurn:
    """Full deduplicated corpus catalog + per-chat 4-dim avoidance state prepared before selection."""

    corpus: CorpusCatalog
    stickers: StickerCatalog
    summary: CatalogSummary
    prompt_corpus: CorpusCatalog | None = None
    avoid_text_hashes: set[str] = field(default_factory=set)
    avoid_sticker_ids: set[str] = field(default_factory=set)
    opponent_text_hashes: set[str] = field(default_factory=set)
    avoid_lines: list[str] = field(default_factory=list)
    legacy_hits: list[dict[str, Any]] = field(default_factory=list)


def _draft_to_action(draft: DraftDecision, critic: CriticReport) -> dict[str, Any]:
    if draft.action == "silent":
        return {**SILENT_ACTION, "via": draft.via}
    if draft.action == "sticker":
        out: dict[str, Any] = {
            "action": "sticker",
            "id": draft.sticker_id,
            "items": list(draft.items) if draft.items else [{"type": "sticker", "id": draft.sticker_id}],
            "via": draft.via,
        }
        if draft.source:
            out["source"] = draft.source
        if draft.meta:
            out["meta"] = dict(draft.meta)
        return out
    if critic.verdict == "reject":
        return {**SILENT_ACTION, "via": draft.via}
    if critic.verdict == "revise":
        bubbles = list(critic.final_bubbles)
        items = [{"type": "text", "text": b} for b in bubbles]
    else:
        bubbles = list(draft.bubbles)
        items = list(draft.items) if draft.items else [{"type": "text", "text": b} for b in bubbles]
    if not bubbles and not any(it.get("type") == "sticker" for it in items):
        return {**SILENT_ACTION, "via": draft.via}
    meta = dict(draft.meta)
    meta["count"] = len(items)
    if critic.verdict == "revise":
        meta["critic"] = "revise"
    act = make_reply_action(bubbles, source=draft.source or "corpus", meta=meta, items=items)
    act["via"] = draft.via
    if draft.sticker_id:
        act["sticker_id"] = draft.sticker_id
    return act


def _compute_opponent_hashes(
    rows: list[tuple[str, str, str]],
    bot_name: str,
    quoted_message: tuple[str, str] | None,
    corpus: CorpusCatalog,
) -> set[str]:
    hashes: set[str] = set()
    candidates: list[str] = []
    if rows:
        raw = str(rows[-1][2] or "").strip()
        stripped = strip_leading_bot_mention(raw, bot_name)
        candidates.extend([raw, stripped])
    if quoted_message and quoted_message[1]:
        q_raw = str(quoted_message[1]).strip()
        q_stripped = strip_leading_bot_mention(q_raw, bot_name)
        candidates.extend([q_raw, q_stripped])
    for text in candidates:
        if not text:
            continue
        cid = corpus.exact_to_id.get(text)
        if cid is not None:
            hashes.add(text_digest(corpus.by_id[cid]))
        else:
            hashes.add(text_digest(text))
    return hashes


class CharacterEngine:
    """Per-character full-corpus select-only decision engine exposing Selection, Vision, and Embeddings."""

    def __init__(
        self,
        name: str,
        api_provider: Callable[[], dict[str, Any]],
        *,
        planner: RetrievalPlanner | None = None,
        selector: ReplySelector | None = None,
        critic: ReplyCritic | None = None,
        rng: random.Random | None = None,
        allow_models: bool = True,
        acp_pool: AcpHarnessPool | None = None,
        quota_breaker: QuotaCircuitBreaker | None = None,
        monitor_bus: ModelMonitorBus | None = None,
    ) -> None:
        self.name = name
        self.gateway = OpenAICompatGateway(
            api_provider, allow_models=allow_models, acp_pool=acp_pool,
            quota_breaker=quota_breaker, monitor_bus=monitor_bus,
        )
        self.rng = rng or random.Random()
        self.planner: RetrievalPlanner | None = planner
        self.selector: ReplySelector = selector or FullCorpusSelector(self.gateway, rng=self.rng)
        self.ai_selector = DirectAISelector(self.gateway)
        self.critic: ReplyCritic | None = critic

    async def close(self) -> None:
        await self.gateway.close()

    @property
    def model(self) -> str:
        return self.gateway.chat_model

    @property
    def vision(self) -> str:
        return self.gateway.vision_model

    def inline_vision_enabled(self, chat_override=None) -> bool:
        return self.gateway.inline_vision_enabled(chat_override)

    def embedding_snapshot(self) -> tuple[Any, str, str]:
        """Return an atomic (client, embedding_model, base_url) tuple from a single gateway refresh."""
        cfg, client = self.gateway.refresh()
        model = str(cfg.get("embedding_model") or "") if client else ""
        base_url = str(cfg.get("base_url") or "")
        return (client if model else None), model, base_url

    def embedding_provider(self) -> tuple[Any, str]:
        client, model, _ = self.embedding_snapshot()
        return client, model

    def embedding_base_url(self) -> str:
        _, _, base_url = self.embedding_snapshot()
        return base_url

    async def describe(self, jpeg: bytes) -> str:
        return await self.gateway.describe_image(jpeg)

    async def plan_typed(
        self,
        rows: list[tuple[str, str, str]],
        direct: bool,
        config: dict[str, Any],
        *,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
    ) -> RetrievalPlan:
        if self.planner is None:
            return RetrievalPlan(used_model=False)
        ctx = TurnContext(
            bot_id=bot_id,
            bot_name=self.name,
            chat_key=chat_key,
            rows=rows,
            direct=direct,
            private=private,
            quoted_message=quoted_message,
            visual_tags=visual,
            timing=timing,
            persona=str(config.get("persona") or ""),
            persona_memory=str(config.get("persona_memory") or ""),
            tone=str(config.get("tone") or "语气自然轻松，短句连发像真人在群里聊天。"),
            labels=dict(config.get("labels") or {}),
            cooling=set(config.get("cooling") or ()),
            has_corpus=bool(config.get("has_corpus", True)),
        )
        return await self.planner.plan(ctx)

    async def decide_full_corpus(
        self,
        rows: list[tuple[str, str, str]],
        direct: bool,
        *,
        corpus: CorpusCatalog,
        prompt_corpus: CorpusCatalog | None = None,
        stickers: StickerCatalog | None = None,
        panel: Any = None,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        config: dict[str, Any] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        quoted_context: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...] = (),
        visual: str | None = None,
        turn_images: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...] = (),
        avoid_lines: list[str] | None = None,
        avoid_text_hashes: set[str] | None = None,
        avoid_sticker_ids: set[str] | None = None,
        opponent_text_hashes: set[str] | None = None,
        plan: RetrievalPlan | None = None,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> tuple[dict[str, Any], DraftDecision, CriticReport]:
        eff_cfg = dict(config or {})
        resolved_options = {"reply"} if direct else (set(options or ()) & {"reply"})
        pol = eff_cfg.get("reply_policy") if isinstance(eff_cfg.get("reply_policy"), dict) else {}
        br = pol.get("bubble_range")
        if isinstance(br, (list, tuple)) and len(br) == 2:
            min_b, max_b = int(br[0]), int(br[1])
        else:
            min_b, max_b = 2, 5

        labels = dict(eff_cfg.get("labels") or {})
        stk_catalog = stickers if stickers is not None else build_sticker_catalog(labels)
        reply_mode = "ai" if eff_cfg.get("reply_mode") == "ai" else "corpus"
        is_dry_run = bool(eff_cfg.get("_dry_run", False))
        is_sandbox = bool(eff_cfg.get("_sandbox", False))
        expected_tool_epoch = eff_cfg.get("_tool_epoch") if type(eff_cfg.get("_tool_epoch")) is int else None
        tool_auth_check = eff_cfg.get("_tool_auth_check") if callable(eff_cfg.get("_tool_auth_check")) else None
        allow_tools = bool(reply_mode == "ai" and not is_dry_run and eff_cfg.get("allow_harness_tools", False))
        workspace_dir = str(eff_cfg.get("harness_workspace") or "").strip() if allow_tools else ""
        opp_hashes = (
            set()
            if reply_mode == "ai"
            else (
                set(opponent_text_hashes)
                if opponent_text_hashes is not None
                else _compute_opponent_hashes(rows, self.name, quoted_message, corpus)
            )
        )
        merged_avoid_text = set() if reply_mode == "ai" else (set(avoid_text_hashes or ()) | set(eff_cfg.get("cooling") or ()))
        merged_avoid_stk = set(avoid_sticker_ids or ()) | set(eff_cfg.get("avoid_sticker_ids") or ())

        ctx = TurnContext(
            bot_id=bot_id,
            bot_name=self.name,
            chat_key=chat_key,
            rows=rows,
            direct=direct,
            private=private,
            quoted_message=quoted_message,
            quoted_context=quoted_context,
            visual_tags=visual,
            inline_image_names=tuple(name for name, _ in (turn_images or ())),
            chat_model_override=None if private else (
                eff_cfg.get("chat_model_override")
                or effective_chat_model_override(eff_cfg.get("group_policies"), chat_key)
            ),
            timing=timing,
            persona=str(eff_cfg.get("persona") or ""),
            persona_memory=str(eff_cfg.get("persona_memory") or ""),
            tone=str(eff_cfg.get("tone") or "语气自然轻松，短句连发像真人在群里聊天。"),
            labels=labels,
            cooling=merged_avoid_text,
            avoid_lines=tuple(avoid_lines or ()),
            avoid_text_hashes=merged_avoid_text,
            avoid_sticker_ids=merged_avoid_stk,
            opponent_text_hashes=opp_hashes,
            options=resolved_options,
            enable_critic=bool(reply_mode != "ai" and self.critic is not None and eff_cfg.get("enable_critic", True)),
            has_corpus=corpus.unique_count > 0,
            min_bubbles=min_b,
            max_bubbles=max_b,
            reply_mode=reply_mode,
            allow_tools=allow_tools,
            workspace_dir=workspace_dir,
            dry_run=is_dry_run,
            sandbox=is_sandbox,
            expected_tool_epoch=expected_tool_epoch,
            tool_auth_check=tool_auth_check,
        )
        eff_plan = plan or RetrievalPlan()
        allowed_replies = set(corpus.by_id.values())
        allowed_stickers = set(labels.keys())
        used_builtin_ai = False

        if ctx.reply_mode == "ai" and isinstance(self.selector, FullCorpusSelector):
            used_builtin_ai = True
            draft = await self.ai_selector.generate(
                ctx,
                stk_catalog,
                panel=panel,
                turn_images=turn_images,
                on_progress=on_progress,
            )
            corpus_map: dict[str, dict[str, Any]] = {}
        elif isinstance(self.selector, FullCorpusSelector):
            draft = await self.selector.select_from_catalog(
                ctx,
                corpus,
                stk_catalog,
                panel=panel,
                prompt_corpus=prompt_corpus,
                turn_images=turn_images,
                on_progress=on_progress,
            )
            corpus_map = {str(cid): {"id": cid, "reply": rep} for cid, rep in corpus.entries}
        else:
            hits = [{"id": cid, "reply": rep} for cid, rep in corpus.entries]
            draft, corpus_map = await self.selector.select(ctx, hits, eff_plan)

        if self.critic is not None and ctx.enable_critic:
            critic = await self.critic.critique(ctx, draft, corpus_map, eff_plan)
        else:
            critic = CriticReport(
                enabled=False,
                verdict="skipped",
                input_ids=list(draft.selected_ids),
                kept_ids=list(draft.selected_ids),
                input_bubbles=list(draft.bubbles),
                final_bubbles=list(draft.bubbles),
            )

        final_act = _draft_to_action(draft, critic)
        trusted_ai_act = (
            rebuild_trusted_ai_action(draft, final_act)
            if used_builtin_ai and final_act.get("source") == "ai_direct"
            else None
        )
        is_ai_direct = trusted_ai_act is not None
        if is_ai_direct:
            final_act = trusted_ai_act
        else:
            # Strip any spoofed built-in AI source and sanitize backup candidates from custom plugins.
            if final_act.get("source") == "ai_direct":
                final_act["source"] = "corpus"
            meta = final_act.get("meta")
            if isinstance(meta, dict) and isinstance(meta.get("backup_candidates"), list):
                safe_backups: list[dict[str, Any]] = []
                for bc in meta["backup_candidates"]:
                    if not isinstance(bc, dict) or not isinstance(bc.get("items"), list):
                        continue
                    bc_ok = all(
                        isinstance(it, dict)
                        and (
                            (it.get("type") == "text" and str(it.get("text") or "") in allowed_replies)
                            or (it.get("type") == "sticker" and str(it.get("id") or "") in allowed_stickers)
                        )
                        for it in bc["items"]
                    )
                    if bc_ok and bc["items"]:
                        safe_backups.append(bc)
                meta["backup_candidates"] = safe_backups
        # Strict canonical verification guard: in corpus mode every text bubble MUST exist verbatim in corpus;
        # in both modes every sticker MUST be enabled in allowed_stickers.
        if final_act.get("action") == "reply":
            bubbles = list(final_act.get("bubbles") or [])
            items = list(final_act.get("items") or [])
            text_ok = (
                all(isinstance(b, str) and bool(b.strip()) for b in bubbles)
                if is_ai_direct
                else all(isinstance(b, str) and b in allowed_replies for b in bubbles)
            )
            items_ok = all(
                isinstance(it, dict)
                and (
                    (
                        it.get("type") == "text"
                        and (
                            bool(str(it.get("text") or "").strip())
                            if is_ai_direct
                            else str(it.get("text") or "") in allowed_replies
                        )
                    )
                    or (it.get("type") == "sticker" and str(it.get("id") or "") in allowed_stickers)
                )
                for it in items
            )
            if (not bubbles and not items) or not text_ok or not items_ok:
                return (
                    {**SILENT_ACTION, "via": draft.via},
                    DraftDecision(
                        action="silent",
                        via=draft.via,
                        tier="silent",
                        model=draft.model,
                        elapsed_ms=draft.elapsed_ms,
                        error="non_canonical_reply_rejected",
                    ),
                    CriticReport(
                        enabled=critic.enabled,
                        verdict="reject",
                        input_bubbles=list(draft.bubbles),
                        dropped_bubbles=list(draft.bubbles),
                        final_bubbles=[],
                        error="non_canonical_reply_rejected",
                    ),
                )
        elif final_act.get("action") == "sticker":
            stk_id = str(final_act.get("id") or "")
            items = list(final_act.get("items") or [])
            items_ok = all(
                isinstance(it, dict)
                and it.get("type") == "sticker"
                and str(it.get("id") or "") in allowed_stickers
                for it in items
            )
            if stk_id not in allowed_stickers or not items_ok:
                return (
                    {**SILENT_ACTION, "via": draft.via},
                    DraftDecision(
                        action="silent",
                        via=draft.via,
                        tier="silent",
                        model=draft.model,
                        elapsed_ms=draft.elapsed_ms,
                        error="non_canonical_sticker_rejected",
                    ),
                    critic,
                )
            final_act["items"] = [{"type": "sticker", "id": stk_id}]
        return final_act, draft, critic

    async def decide_with_report(
        self,
        rows: list[tuple[str, str, str]],
        direct: bool,
        *,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        config: dict[str, Any],
        corpus_hits: list[dict[str, Any]] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        plan: RetrievalPlan | None = None,
    ) -> tuple[dict[str, Any], DraftDecision, CriticReport]:
        canonical_hits = [copy.deepcopy(h) for h in (corpus_hits or []) if isinstance(h, dict)]
        catalog = build_catalog_from_hits(canonical_hits)
        return await self.decide_full_corpus(
            rows,
            direct,
            corpus=catalog,
            bot_id=bot_id,
            chat_key=chat_key,
            private=private,
            config=config,
            options=options,
            timing=timing,
            quoted_message=quoted_message,
            visual=visual,
            plan=plan,
        )

    async def decide(
        self,
        rows: list[tuple[str, str, str]],
        direct: bool,
        *,
        config: dict[str, Any],
        corpus_hits: list[dict[str, Any]] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        act, _, _ = await self.decide_with_report(
            rows,
            direct,
            config=config,
            corpus_hits=corpus_hits,
            options=options,
            timing=timing,
            quoted_message=quoted_message,
            visual=visual,
        )
        return act


class DecisionCoordinator:
    """Orchestrates full-corpus catalog packing, per-chat 4-dim avoidance, selection, and TurnTrace recording."""

    def __init__(self, retrieval: RetrievalPipeline | None = None) -> None:
        self.retrieval = retrieval or DEFAULT_RETRIEVAL_PIPELINE

    async def prepare_full_corpus(
        self,
        *,
        panel: Any,
        rows: list[tuple[str, str, str]],
        bot_name: str,
        config: dict[str, Any],
        chat: str,
        quoted_message: tuple[str, str] | None = None,
        pending_texts: set[str] | frozenset[str] = frozenset(),
        pending_stickers: set[str] | frozenset[str] = frozenset(),
        exclude_current: bool = True,
        tracer: TurnTraceBuilder | None = None,
    ) -> PreparedTurn:
        t0 = time.monotonic()
        labels = dict(config.get("labels") or {})
        stickers = build_sticker_catalog(labels)

        if tracer is not None:
            tracer.mark_stage("preparing")

        reply_mode = "ai" if config.get("reply_mode") == "ai" else "corpus"
        if reply_mode == "ai" or not panel or not await asyncio.to_thread(panel.has_corpus):
            empty_cat = build_corpus_catalog(())
            avoid_sticker_ids: set[str] = set(pending_stickers)
            if panel and stickers.count > 0:
                stk_state = await asyncio.to_thread(
                    panel.get_chat_avoid_state,
                    chat,
                    sticker_ids=tuple(labels.keys()),
                )
                avoid_sticker_ids.update(stk_state.get("sticker_ids") or ())
            avoid_lines = stickers.resolve_avoid_lines(avoid_sticker_ids) if stickers.count > 0 else []
            summary = CatalogSummary(
                avoid_count=len(avoid_lines),
                avoid_sticker_count=len(avoid_sticker_ids),
                sticker_count=stickers.count,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                mode=reply_mode,
            )
            if tracer is not None:
                tracer.record_catalog(summary)
            return PreparedTurn(
                corpus=empty_cat,
                prompt_corpus=empty_cat,
                stickers=stickers,
                summary=summary,
                avoid_sticker_ids=avoid_sticker_ids,
                avoid_lines=avoid_lines,
            )

        unique_replies, total_rows, digest = await asyncio.to_thread(panel.get_full_unique_replies)
        corpus = await asyncio.to_thread(
            build_corpus_catalog, unique_replies, total_rows=total_rows, digest=digest
        )

        avoid_state = await asyncio.to_thread(
            panel.get_chat_avoid_state,
            chat,
            sticker_ids=tuple(labels.keys()),
            reply_policy=config.get("reply_policy"),
        )
        avoid_text_hashes: set[str] = set(avoid_state.get("text_hashes") or ())
        avoid_text_order: list[str] = list(avoid_state.get("text_order") or ())
        avoid_sticker_ids: set[str] = set(avoid_state.get("sticker_ids") or ())

        # Fold in concurrent in-flight texts/stickers for this chat (4th avoidance dimension).
        for pt in pending_texts:
            h = text_digest(pt)
            if h not in avoid_text_hashes:
                avoid_text_hashes.add(h)
                avoid_text_order.insert(0, h)
        avoid_sticker_ids.update(pending_stickers)

        opp_hashes = (
            _compute_opponent_hashes(rows, bot_name, quoted_message, corpus)
            if exclude_current
            else set()
        )

        # Build prompt avoid lines: opponent's just-said line first, then most-recent sent texts & stickers (<= 400 lines).
        prompt_hash_order: list[str] = []
        for h in opp_hashes:
            if h not in prompt_hash_order:
                prompt_hash_order.append(h)
        for h in avoid_text_order:
            if h not in prompt_hash_order:
                prompt_hash_order.append(h)
        avoid_lines = corpus.resolve_avoid_lines(prompt_hash_order, limit=MAX_AVOID_PROMPT_LINES)
        if stickers.count > 0 and avoid_sticker_ids and len(avoid_lines) < MAX_AVOID_PROMPT_LINES:
            avoid_lines.extend(
                stickers.resolve_avoid_lines(avoid_sticker_ids)[: MAX_AVOID_PROMPT_LINES - len(avoid_lines)]
            )

        query = strip_leading_bot_mention(rows[-1][2], bot_name) if rows else ""
        if not query and quoted_message and quoted_message[1]:
            query = strip_leading_bot_mention(quoted_message[1], bot_name)
        budget = max_corpus_chars_budget()
        eff_corpus, truncated_to_budget = await asyncio.to_thread(
            fit_catalog_to_budget,
            corpus,
            max_chars=budget,
            query=query,
            avoid_hashes=avoid_text_hashes | opp_hashes,
        )

        summary = CatalogSummary(
            total_rows=total_rows,
            unique_count=corpus.unique_count,
            included_count=eff_corpus.unique_count,
            total_chars=eff_corpus.total_chars,
            est_tokens=eff_corpus.est_tokens,
            digest=corpus.digest,
            truncated_to_budget=truncated_to_budget,
            avoid_count=len(avoid_lines),
            avoid_sticker_count=len(avoid_sticker_ids),
            sticker_count=stickers.count,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if tracer is not None:
            tracer.record_catalog(summary)

        # Lightweight preview hits bounded strictly at CANDIDATE_LIMIT without hashing the entire corpus.
        blocked_all = avoid_text_hashes | opp_hashes
        legacy_hits: list[dict[str, Any]] = []
        for cid, rep in corpus.entries:
            if text_digest(rep) in blocked_all:
                continue
            legacy_hits.append({"id": cid, "reply": rep, "trigger": "", "speaker": ""})
            if len(legacy_hits) >= CANDIDATE_LIMIT:
                break

        return PreparedTurn(
            corpus=corpus,
            prompt_corpus=eff_corpus,
            stickers=stickers,
            summary=summary,
            avoid_text_hashes=avoid_text_hashes,
            avoid_sticker_ids=avoid_sticker_ids,
            opponent_text_hashes=opp_hashes,
            avoid_lines=avoid_lines,
            legacy_hits=legacy_hits,
        )

    async def run_prepared_selection(
        self,
        *,
        prepared: PreparedTurn,
        panel: Any,
        engine: Any,
        rows: list[tuple[str, str, str]],
        direct: bool,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        config: dict[str, Any] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        quoted_context: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...] = (),
        visual: str | None = None,
        turn_images: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...] = (),
        tracer: TurnTraceBuilder | None = None,
    ) -> tuple[dict[str, Any], DraftDecision, CriticReport]:
        eff_cfg = dict(config or {})
        if tracer is not None:
            tracer.mark_stage("selecting", model=getattr(engine, "model", ""))

        if hasattr(engine, "decide_full_corpus"):
            action, draft, critic = await engine.decide_full_corpus(
                rows,
                direct,
                corpus=prepared.corpus,
                prompt_corpus=prepared.prompt_corpus,
                stickers=prepared.stickers,
                panel=panel,
                bot_id=bot_id,
                chat_key=chat_key,
                private=private,
                config=eff_cfg,
                options=options,
                timing=timing,
                quoted_message=quoted_message,
                quoted_context=quoted_context,
                visual=visual,
                turn_images=turn_images,
                avoid_lines=prepared.avoid_lines,
                avoid_text_hashes=prepared.avoid_text_hashes,
                avoid_sticker_ids=prepared.avoid_sticker_ids,
                opponent_text_hashes=prepared.opponent_text_hashes,
                on_progress=tracer.selection_progress if tracer is not None else None,
            )
        else:
            # Compatibility path for custom / mock engines in tests
            action, draft, critic = await self.run_selection_and_critic(
                engine=engine,
                rows=rows,
                direct=direct,
                bot_id=bot_id,
                chat_key=chat_key,
                private=private,
                config=eff_cfg,
                corpus_hits=prepared.legacy_hits,
                options=options,
                timing=timing,
                quoted_message=quoted_message,
                visual=visual,
                cooling_hashes=prepared.avoid_text_hashes,
                tracer=None,
            )

        # Unified unforgeable trusted-source guard: only an intact _TrustedAISnapshot from
        # built-in DirectAISelector may emit source="ai_direct", rebuilt from immutable items.
        # Non-AI actions are isolated with deepcopy so external engines cannot mutate returned dicts later.
        if action.get("source") == "ai_direct":
            rebuilt = rebuild_trusted_ai_action(draft, action)
            if rebuilt is None:
                action = {**SILENT_ACTION, "via": action.get("via") or "model"}
                draft = DraftDecision(
                    action="silent",
                    via=draft.via,
                    tier="silent",
                    model=draft.model,
                    elapsed_ms=draft.elapsed_ms,
                    error="non_canonical_reply_rejected",
                )
            else:
                action = rebuilt
        else:
            action = copy.deepcopy(action)

        if tracer is not None:
            if action.get("action") in {"reply", "sticker"}:
                verify_detail = (
                    "复核回复与发送条件"
                    if eff_cfg.get("reply_mode") == "ai"
                    else "复核原话与发送条件"
                )
                tracer.mark_stage("verifying", model=draft.model, detail=verify_detail)
            tracer.record_selection(draft)
            if critic.enabled or critic.verdict != "skipped":
                tracer.record_critic(critic)
        return action, draft, critic

    async def run_turn(
        self,
        *,
        panel: Any,
        engine: Any,
        rows: list[tuple[str, str, str]],
        direct: bool,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        config: dict[str, Any] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        exclude_current: bool = True,
        pending_texts: set[str] | frozenset[str] = frozenset(),
        pending_stickers: set[str] | frozenset[str] = frozenset(),
        tracer: TurnTraceBuilder | None = None,
    ) -> tuple[dict[str, Any], DraftDecision, CriticReport, PreparedTurn]:
        eff_cfg = dict(config or {})
        bot_name = str(getattr(engine, "name", "机器人") or "机器人")
        prepared = await self.prepare_full_corpus(
            panel=panel,
            rows=rows,
            bot_name=bot_name,
            config=eff_cfg,
            chat=chat_key,
            quoted_message=quoted_message,
            pending_texts=pending_texts,
            pending_stickers=pending_stickers,
            exclude_current=exclude_current,
            tracer=tracer,
        )
        action, draft, critic = await self.run_prepared_selection(
            prepared=prepared,
            panel=panel,
            engine=engine,
            rows=rows,
            direct=direct,
            bot_id=bot_id,
            chat_key=chat_key,
            private=private,
            config=eff_cfg,
            options=options,
            timing=timing,
            quoted_message=quoted_message,
            visual=visual,
            tracer=tracer,
        )
        return action, draft, critic, prepared

    async def run_retrieval(
        self,
        *,
        panel: Any,
        rows: list[tuple[str, str, str]],
        engine: Any,
        direct: bool,
        config: dict[str, Any],
        chat: str,
        bot_id: str = "",
        private: bool = False,
        top_k: int = CANDIDATE_LIMIT,
        exclude_current: bool = False,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        tracer: TurnTraceBuilder | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], RetrievalPlan, RecallReport]:
        """Compatibility wrapper preparing full-corpus catalog & avoidance without running HyDE LLM planning."""
        _ = (direct, bot_id, private, top_k, visual, timing)
        prepared = await self.prepare_full_corpus(
            panel=panel,
            rows=rows,
            bot_name=str(getattr(engine, "name", "机器人") or "机器人"),
            config=config,
            chat=chat,
            quoted_message=quoted_message,
            exclude_current=exclude_current,
            tracer=tracer,
        )
        plan = RetrievalPlan(used_model=False)
        recall = RecallReport(
            candidates=prepared.legacy_hits,
            recalled=prepared.summary.unique_count,
            cooldown_filtered=prepared.summary.avoid_count,
            fresh_count=max(0, prepared.summary.unique_count - prepared.summary.avoid_count),
            candidate_count=prepared.summary.included_count,
            context_count=min(len(rows), 36),
            cooling_hashes=set(prepared.avoid_text_hashes),
            elapsed_ms=prepared.summary.elapsed_ms,
        )
        return prepared.legacy_hits, prepared.summary.to_dict(), plan, recall

    async def run_selection_and_critic(
        self,
        *,
        engine: Any,
        rows: list[tuple[str, str, str]],
        direct: bool,
        bot_id: str = "",
        chat_key: str = "",
        private: bool = False,
        config: dict[str, Any] | None = None,
        corpus_hits: list[dict[str, Any]] | None = None,
        options: set[str] | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        plan: RetrievalPlan | None = None,
        cooling_hashes: set[str] | None = None,
        tracer: TurnTraceBuilder | None = None,
    ) -> tuple[dict[str, Any], DraftDecision, CriticReport]:
        eff_cfg = dict(config or {})
        if cooling_hashes:
            eff_cfg["cooling"] = set(cooling_hashes)

        if tracer is not None:
            tracer.mark_stage("selecting", model=getattr(engine, "model", ""))

        canonical_hits = [copy.deepcopy(h) for h in (corpus_hits or []) if isinstance(h, dict)]
        allowed_replies = {str(h.get("reply")) for h in canonical_hits if h.get("reply")}

        if hasattr(engine, "decide_with_report"):
            action, draft, critic = await engine.decide_with_report(
                rows,
                direct,
                bot_id=bot_id,
                chat_key=chat_key,
                private=private,
                config=eff_cfg,
                corpus_hits=canonical_hits,
                options=options,
                timing=timing,
                quoted_message=quoted_message,
                visual=visual,
                plan=plan,
            )
        else:
            t0 = time.monotonic()
            action = await engine.decide(
                rows,
                direct,
                private=private,
                options=options,
                timing=timing,
                quoted_message=quoted_message,
                corpus_hits=[copy.deepcopy(h) for h in canonical_hits],
                **({"config": eff_cfg} if eff_cfg else {}),
                **({"visual": visual} if visual else {}),
            )
            ms = int((time.monotonic() - t0) * 1000)
            if action.get("source") == "ai_direct":
                # Only the built-in DirectAISelector may emit trusted ai_direct replies.
                action = {**SILENT_ACTION, "via": action.get("via") or "model"}
            elif action.get("action") == "reply" and allowed_replies:
                bubbles = list(action.get("bubbles") or [])
                if not bubbles or not all(isinstance(b, str) and b in allowed_replies for b in bubbles):
                    action = {**SILENT_ACTION, "via": action.get("via") or "model"}
            draft = DraftDecision(
                action=str(action.get("action") or "silent"),
                bubbles=list(action.get("bubbles") or []),
                items=list(action.get("items") or [{"type": "text", "text": b} for b in (action.get("bubbles") or [])]),
                sticker_id=str(action.get("id") or ""),
                source=str(action.get("source") or ""),
                via=str(action.get("via") or "model"),
                model=str(getattr(engine, "model", "")),
                elapsed_ms=ms,
            )
            critic = CriticReport(
                enabled=False,
                verdict="skipped",
                input_bubbles=list(draft.bubbles),
                final_bubbles=list(draft.bubbles),
            )

        if action.get("source") == "ai_direct":
            rebuilt = rebuild_trusted_ai_action(draft, action)
            if rebuilt is None:
                action = {**SILENT_ACTION, "via": action.get("via") or "model"}
                draft = DraftDecision(
                    action="silent",
                    via=draft.via,
                    tier="silent",
                    model=draft.model,
                    elapsed_ms=draft.elapsed_ms,
                    error="non_canonical_reply_rejected",
                )
            else:
                action = rebuilt
        else:
            action = copy.deepcopy(action)

        if tracer is not None:
            tracer.record_selection(draft)
            if critic.enabled or critic.verdict != "skipped":
                tracer.record_critic(critic)
        return action, draft, critic


Engine = CharacterEngine
DEFAULT_DECISION_COORDINATOR = DecisionCoordinator()
