"""DecisionCoordinator & CharacterEngine unifying Planner, RetrievalPipeline, Selector, Critic, and TurnTraceBuilder."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any, Callable

from relic.domain.pipeline import CriticReport, DraftDecision, RecallReport, RetrievalPlan, TurnContext, TurnOutcome
from relic.domain.ports import ReplyCritic, ReplySelector, RetrievalPlanner
from relic.observability.tracer import TurnTraceBuilder
from relic.pipeline.decision.critic import DeletionOnlyCritic
from relic.pipeline.decision.planner import HydeRetrievalPlanner
from relic.pipeline.decision.selector import SILENT_ACTION, ToolCallingSelector, make_reply_action
from relic.pipeline.retrieval.quality import CANDIDATE_LIMIT
from relic.pipeline.retrieval.service import DEFAULT_RETRIEVAL_PIPELINE, RetrievalPipeline
from relic.providers.openai_compat import OpenAICompatGateway


def _build_final_action(draft: DraftDecision, critic: CriticReport) -> dict[str, Any]:
    if draft.action == "silent":
        return {**SILENT_ACTION, "via": draft.via}
    if draft.action == "sticker":
        return {"action": "sticker", "id": draft.sticker_id, "via": draft.via}
    if critic.verdict == "reject":
        return {**SILENT_ACTION, "via": draft.via}
    bubbles = critic.final_bubbles if critic.verdict == "revise" else draft.bubbles
    if not bubbles:
        return {**SILENT_ACTION, "via": draft.via}
    meta = dict(draft.meta)
    meta["count"] = len(bubbles)
    if critic.verdict == "revise":
        meta["critic"] = "revise"
    act = make_reply_action(bubbles, source=draft.source or "corpus", meta=meta)
    act["via"] = draft.via
    return act


class CharacterEngine:
    """Per-character pluggable decision engine exposing Planner, Selector, Critic, Vision, and Embeddings."""

    def __init__(
        self,
        name: str,
        api_provider: Callable[[], dict[str, Any]],
        *,
        planner: RetrievalPlanner | None = None,
        selector: ReplySelector | None = None,
        critic: ReplyCritic | None = None,
    ) -> None:
        self.name = name
        self.gateway = OpenAICompatGateway(api_provider)
        self.planner: RetrievalPlanner = planner or HydeRetrievalPlanner(self.gateway)
        self.selector: ReplySelector = selector or ToolCallingSelector(self.gateway)
        self.critic: ReplyCritic = critic or DeletionOnlyCritic(self.gateway)

    async def close(self) -> None:
        await self.gateway.close()

    @property
    def model(self) -> str:
        return self.gateway.chat_model

    @property
    def vision(self) -> str:
        return self.gateway.vision_model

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

    async def plan_retrieval(
        self,
        rows: list[tuple[str, str, str]],
        direct: bool,
        config: dict[str, Any],
        *,
        quoted_message: tuple[str, str] | None = None,
        visual: str | None = None,
        timing: tuple[dict[str, int], int | None] | None = None,
    ) -> dict[str, Any]:
        plan_obj = await self.plan_typed(
            rows,
            direct,
            config,
            quoted_message=quoted_message,
            visual=visual,
            timing=timing,
        )
        return plan_obj.to_meta_dict()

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
            persona_memory=str(config.get("persona_memory") or ""),
            tone=str(config.get("tone") or "语气自然轻松，短句连发像真人在群里聊天。"),
            labels=dict(config.get("labels") or {}),
            cooling=set(config.get("cooling") or ()),
            has_corpus=bool(config.get("has_corpus", True)),
        )
        return await self.planner.plan(ctx)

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
        resolved_options = {"reply"} if direct else (set(options or ()) & {"reply"})
        pol = config.get("reply_policy") if isinstance(config.get("reply_policy"), dict) else {}
        br = pol.get("bubble_range")
        if isinstance(br, (list, tuple)) and len(br) == 2:
            min_b, max_b = int(br[0]), int(br[1])
        else:
            min_b, max_b = 2, 5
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
            persona_memory=str(config.get("persona_memory") or ""),
            tone=str(config.get("tone") or "语气自然轻松，短句连发像真人在群里聊天。"),
            labels=dict(config.get("labels") or {}),
            cooling=set(config.get("cooling") or ()),
            options=resolved_options,
            enable_critic=bool(config.get("enable_critic", True)),
            min_bubbles=min_b,
            max_bubbles=max_b,
        )
        eff_plan = plan or RetrievalPlan(
            reply_intent=str(config.get("reply_intent") or ""),
            mood=str(config.get("mood") or ""),
        )
        canonical_hits = [copy.deepcopy(h) for h in (corpus_hits or []) if isinstance(h, dict)]
        allowed_replies = {str(h.get("reply")) for h in canonical_hits if h.get("reply")}
        draft, corpus_map = await self.selector.select(
            ctx, [copy.deepcopy(h) for h in canonical_hits], eff_plan
        )
        critic = await self.critic.critique(ctx, draft, corpus_map, eff_plan)
        final_act = _build_final_action(draft, critic)
        if final_act.get("action") == "reply":
            bubbles = list(final_act.get("bubbles") or [])
            if not bubbles or not all(isinstance(b, str) and b in allowed_replies for b in bubbles):
                return (
                    {**SILENT_ACTION, "via": draft.via},
                    DraftDecision(
                        action="silent",
                        via=draft.via,
                        model=draft.model,
                        elapsed_ms=draft.elapsed_ms,
                        error="non_canonical_reply_rejected",
                    ),
                    CriticReport(
                        enabled=critic.enabled,
                        verdict="reject",
                        input_ids=list(critic.input_ids),
                        kept_ids=[],
                        input_bubbles=list(critic.input_bubbles),
                        dropped_bubbles=list(critic.input_bubbles),
                        final_bubbles=[],
                        elapsed_ms=critic.elapsed_ms,
                        error="non_canonical_reply_rejected",
                    ),
                )
        return final_act, draft, critic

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
    """End-to-end online pipeline orchestrator recording stage spans into TurnTraceBuilder."""

    def __init__(self, retrieval: RetrievalPipeline | None = None) -> None:
        self.retrieval = retrieval or DEFAULT_RETRIEVAL_PIPELINE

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
        if not panel or not rows or not await asyncio.to_thread(panel.has_corpus):
            empty_plan = RetrievalPlan()
            empty_recall = RecallReport(context_count=min(len(rows), 36))
            if tracer is not None:
                tracer.record_plan(empty_plan)
                tracer.record_recall(empty_recall)
            return [], empty_recall.to_legacy_meta(empty_plan), empty_plan, empty_recall

        if tracer is not None:
            tracer.mark_stage("planning", model=getattr(engine, "model", ""))

        t_plan = time.monotonic()
        if hasattr(engine, "plan_typed"):
            plan_obj = await engine.plan_typed(
                rows,
                direct,
                config,
                bot_id=bot_id,
                chat_key=chat,
                private=private,
                quoted_message=quoted_message,
                visual=visual,
                timing=timing,
            )
        else:
            raw_plan = await engine.plan_retrieval(
                rows, direct, config, quoted_message=quoted_message, visual=visual, timing=timing
            )
            plan_obj = RetrievalPlan(
                queries=list(raw_plan.get("queries") or []),
                mood=str(raw_plan.get("mood") or ""),
                reply_intent=str(raw_plan.get("reply_intent") or ""),
                response_act=list(raw_plan.get("response_act") or []),
                used_model=bool(getattr(engine, "model", "")),
                model=str(getattr(engine, "model", "")),
                elapsed_ms=int((time.monotonic() - t_plan) * 1000),
            )
        if tracer is not None:
            tracer.record_plan(plan_obj)
            tracer.mark_stage("recalling", model=getattr(engine, "model", ""))

        if hasattr(engine, "embedding_snapshot"):
            emb_client, emb_model, emb_base = engine.embedding_snapshot()
        else:
            emb_client, emb_model = (
                engine.embedding_provider()
                if hasattr(engine, "embedding_provider")
                else (None, "")
            )
            emb_base = (
                engine.embedding_base_url() if hasattr(engine, "embedding_base_url") else ""
            )
        turn_ctx = TurnContext(
            bot_id=bot_id,
            bot_name=getattr(engine, "name", "机器人"),
            chat_key=chat,
            rows=rows,
            direct=direct,
            private=private,
            quoted_message=quoted_message,
            visual_tags=visual,
            timing=timing,
            persona_memory=str(config.get("persona_memory") or ""),
            tone=str(config.get("tone") or "语气自然轻松，短句连发像真人在群里聊天。"),
            labels=dict(config.get("labels") or {}),
        )
        recall_report = await self.retrieval.recall_for_turn(
            panel,
            turn_ctx,
            plan_obj,
            embedding_client=emb_client,
            embedding_model=emb_model,
            embedding_base_url=emb_base,
            has_chat_model=bool(getattr(engine, "model", "")),
            top_k=top_k,
            exclude_current=exclude_current,
        )
        if tracer is not None:
            tracer.record_recall(recall_report)

        legacy_meta = recall_report.to_legacy_meta(plan_obj)
        return recall_report.candidates, legacy_meta, plan_obj, recall_report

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
        if plan is not None:
            if plan.reply_intent:
                eff_cfg["reply_intent"] = plan.reply_intent
            if plan.mood:
                eff_cfg["mood"] = plan.mood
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
            if action.get("action") == "reply" and allowed_replies:
                bubbles = list(action.get("bubbles") or [])
                if not bubbles or not all(isinstance(b, str) and b in allowed_replies for b in bubbles):
                    action = {**SILENT_ACTION, "via": action.get("via") or "model"}
            draft = DraftDecision(
                action=str(action.get("action") or "silent"),
                bubbles=list(action.get("bubbles") or []),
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

        if tracer is not None:
            tracer.record_selection(draft)
            tracer.record_critic(critic)
        return action, draft, critic


Engine = CharacterEngine
DEFAULT_DECISION_COORDINATOR = DecisionCoordinator()
