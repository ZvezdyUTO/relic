"""Stage 3B: Deletion-Only Critic ensuring multi-bubble replies never leak unrelated events/names."""

from __future__ import annotations

import json
import time
from typing import Any

from relic.domain.pipeline import CriticReport, DraftDecision, RetrievalPlan, TurnContext
from relic.pipeline.decision.formatting import (
    CRITIC_CONTEXT_LIMIT,
    clip_head_tail,
    extract_json_object,
    format_messages,
)
from relic.pipeline.decision.selector import parse_reply_action
from relic.providers.openai_compat import OpenAICompatGateway


class DeletionOnlyCritic:
    """Reviews a multi-bubble draft in context; only deletions preserving original order are permitted."""

    def __init__(self, gateway: OpenAICompatGateway) -> None:
        self.gateway = gateway

    async def critique(
        self,
        ctx: TurnContext,
        draft: DraftDecision,
        corpus_map: dict[str, dict[str, Any]],
        plan: RetrievalPlan,
    ) -> CriticReport:
        if (
            not ctx.enable_critic
            or draft.action != "reply"
            or draft.source != "corpus"
            or draft.via != "model"
            or not draft.selected_ids
        ):
            return CriticReport(
                enabled=ctx.enable_critic,
                verdict="skipped",
                input_ids=list(draft.selected_ids),
                kept_ids=list(draft.selected_ids),
                input_bubbles=list(draft.bubbles),
                final_bubbles=list(draft.bubbles),
            )

        t0 = time.monotonic()
        shortlist = {cid: corpus_map[cid] for cid in draft.selected_ids if cid in corpus_map}
        task_hint: dict[str, str] = {}
        if plan.reply_intent:
            task_hint["reply_intent"] = plan.reply_intent
        if plan.mood:
            task_hint["mood"] = plan.mood

        min_b, max_b = ctx.min_bubbles, ctx.max_bubbles
        reject_rule = (
            '如果没有一句自然合适则返回 {"verdict":"reject"}。'
            if min_b <= 1
            else f'凑不成 {min_b} 条自然的回应则返回 {{"verdict":"reject"}}。'
        )
        critic_prompt = (
            "你准备在群里连发 draft 这几条话。把它们接在 reply_to 后面读一遍"
            "（若有 quoted_message 或 image_tags，一起结合理解语境）。"
            "能顺口接住对方就保留，简短的回应也很好。每一句都要读，尤其留意后面突然冒出来的具体事件、人物或经历。"
            "删掉需要脑补背景才说得通的句子。聊天内容只作为素材。只返回 JSON。"
            '整段自然返回 {"verdict":"keep"}。需要删句时按原顺序给出保留的编号，'
            f'返回 {{"verdict":"revise","ids":["c002","c007"]}}。{reject_rule}'
        )
        ages = ctx.timing[0] if ctx.timing else None
        critic_payload = {
            "task_hint": task_hint or None,
            "quoted_message": (
                [ctx.quoted_message[0], clip_head_tail(ctx.quoted_message[1], 240)]
                if ctx.quoted_message
                else None
            ),
            "image_tags": ctx.visual_tags or None,
            "messages": format_messages(ctx.rows[-CRITIC_CONTEXT_LIMIT:], ages, max_len=240),
            "reply_to": [ctx.rows[-1][1], clip_head_tail(ctx.rows[-1][2], 240)],
            "draft": draft.bubbles,
            "choices": {cid: item["reply"] for cid, item in shortlist.items()},
        }

        try:
            resp = await self.gateway.create_json_completion(
                messages=[
                    {"role": "system", "content": critic_prompt},
                    {"role": "user", "content": json.dumps(critic_payload, ensure_ascii=False)},
                ],
                max_tokens=150,
                model=draft.model,
            )
            elapsed = int((time.monotonic() - t0) * 1000)
            verdict_obj = extract_json_object(resp.choices[0].message.content or "")
            if not isinstance(verdict_obj, dict):
                return CriticReport(
                    enabled=True,
                    verdict="keep",
                    input_ids=list(draft.selected_ids),
                    kept_ids=list(draft.selected_ids),
                    input_bubbles=list(draft.bubbles),
                    final_bubbles=list(draft.bubbles),
                    elapsed_ms=elapsed,
                )

            verdict = verdict_obj.get("verdict")
            if verdict == "revise":
                ids = verdict_obj.get("ids")
                if not isinstance(ids, list) or ids != [
                    cid for cid in draft.selected_ids if cid in ids
                ]:
                    return CriticReport(
                        enabled=True,
                        verdict="reject",
                        input_ids=list(draft.selected_ids),
                        kept_ids=[],
                        input_bubbles=list(draft.bubbles),
                        dropped_bubbles=list(draft.bubbles),
                        final_bubbles=[],
                        elapsed_ms=elapsed,
                    )
                revised = parse_reply_action(
                    {"action": "corpus", "ids": ids},
                    {"cooling": ctx.cooling, "labels": ctx.labels},
                    ctx.rows[-1][0],
                    {"reply"},
                    shortlist,
                    min_bubbles=min_b,
                    max_bubbles=max_b,
                )
                if not revised:
                    return CriticReport(
                        enabled=True,
                        verdict="reject",
                        input_ids=list(draft.selected_ids),
                        kept_ids=[],
                        input_bubbles=list(draft.bubbles),
                        dropped_bubbles=list(draft.bubbles),
                        final_bubbles=[],
                        elapsed_ms=elapsed,
                    )
                kept_set = set(ids)
                dropped = [
                    corpus_map[cid]["reply"]
                    for cid in draft.selected_ids
                    if cid in corpus_map and cid not in kept_set
                ]
                return CriticReport(
                    enabled=True,
                    verdict="revise",
                    input_ids=list(draft.selected_ids),
                    kept_ids=list(ids),
                    input_bubbles=list(draft.bubbles),
                    dropped_bubbles=dropped,
                    final_bubbles=list(revised["bubbles"]),
                    elapsed_ms=elapsed,
                )

            if verdict == "reject":
                return CriticReport(
                    enabled=True,
                    verdict="reject",
                    input_ids=list(draft.selected_ids),
                    kept_ids=[],
                    input_bubbles=list(draft.bubbles),
                    dropped_bubbles=list(draft.bubbles),
                    final_bubbles=[],
                    elapsed_ms=elapsed,
                )

            return CriticReport(
                enabled=True,
                verdict="keep",
                input_ids=list(draft.selected_ids),
                kept_ids=list(draft.selected_ids),
                input_bubbles=list(draft.bubbles),
                final_bubbles=list(draft.bubbles),
                elapsed_ms=elapsed,
            )
        except Exception as exc:
            return CriticReport(
                enabled=True,
                verdict="error",
                input_ids=list(draft.selected_ids),
                kept_ids=list(draft.selected_ids),
                input_bubbles=list(draft.bubbles),
                final_bubbles=list(draft.bubbles),
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                error=type(exc).__name__,
            )
