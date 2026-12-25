"""Sandbox simulator sharing the unified DecisionCoordinator and returning full DecisionTrace."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from relic.domain.models import OWNER_SPEAKER
from relic.observability.tracer import TurnTraceBuilder
from relic.pipeline.decision.coordinator import CharacterEngine, DEFAULT_DECISION_COORDINATOR
from relic.web.deps import WebContext
from relic.web.security import read_json_bounded


def build_simulate_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/bots/{bot_id}/simulate")
    async def simulate(bot_id: str, request: Request) -> Any:
        bid = bot_id.strip().lower()
        body = await read_json_bounded(request)
        epoch = ctx.manager.epoch_for(bid)
        store = ctx.get_panel(bid)
        raw_msg = body.get("message")
        if not isinstance(raw_msg, str):
            return JSONResponse({"error": "请输入 1-500 字的模拟消息"}, status_code=400)
        message = raw_msg.strip()
        if not message or len(message) > 500:
            return JSONResponse({"error": "请输入 1-500 字的模拟消息"}, status_code=400)

        direct = bool(body.get("direct", True))
        use_model = body.get("use_model", True) is True
        record_trace = body.get("record_trace", True) is not False
        exclude_current = body.get("exclude_current", True) is not False
        history = body.get("history")
        quoted = body.get("quoted_message")
        quoted_message: tuple[str, str] | None = None
        rows: list[tuple[str, str, str]] = []
        if isinstance(quoted, list) and len(quoted) == 2 and str(quoted[1]).strip():
            quoted_message = (str(quoted[0])[:20] or "群友", str(quoted[1]).strip()[:1200])
        if isinstance(history, list):
            for idx, item in enumerate(history[-24:]):
                if isinstance(item, list) and len(item) == 2:
                    rows.append((f"sim_h{idx}", str(item[0])[:20], str(item[1])[:300]))
        rows.append(("sim_cur", OWNER_SPEAKER, message))

        cfg = await asyncio.to_thread(store.snapshot, "sim")
        bot_card = ctx.reg.get(bid)
        bot_name = bot_card["name"] if bot_card else "Relic"
        platform = bot_card["platform"] if bot_card else "onebot_v11"
        provider = ctx.reg.get_api_config if use_model else (lambda: {})
        eng = CharacterEngine(bot_name, provider)

        tracer = TurnTraceBuilder(
            bot_id=bid,
            platform=platform,
            chat_key="sandbox",
            chat_name="试聊沙盒",
            mode="simulate",
            direct=direct,
            trigger_mid="sim_cur",
            trigger_uid="sandbox_user",
            trigger_speaker=OWNER_SPEAKER,
            trigger_text=message,
        )
        tracer.record_context(window_count=len(rows), quoted_message=quoted_message)
        pol = dict(cfg.get("reply_policy") or {})
        tracer.record_policy(
            {
                "bubble_range": list(pol.get("bubble_range") or [2, 5]),
                "direct_reply_prob": float(pol.get("direct_reply_prob", 1.0)),
                "hourly_direct_exempt": bool(pol.get("hourly_direct_exempt", False)),
            }
        )

        try:
            attempted = bool(eng.model)
            corpus_hits, meta, plan_obj, recall_rep = await DEFAULT_DECISION_COORDINATOR.run_retrieval(
                panel=store,
                rows=rows,
                engine=eng,
                direct=direct,
                config=cfg,
                chat="sim",
                bot_id=bid,
                exclude_current=exclude_current,
                quoted_message=quoted_message,
                tracer=tracer,
            )
            action, _draft, _critic = await DEFAULT_DECISION_COORDINATOR.run_selection_and_critic(
                engine=eng,
                rows=rows,
                direct=direct,
                bot_id=bid,
                chat_key="sim",
                config=cfg,
                corpus_hits=corpus_hits,
                options={"reply"},
                quoted_message=quoted_message,
                plan=plan_obj,
                cooling_hashes=recall_rep.cooling_hashes,
                tracer=tracer,
            )
        finally:
            await eng.close()

        bubbles = list(action.get("bubbles") or [])
        stk_id = str(action.get("id") or "") if action.get("action") == "sticker" else ""
        outcome = "silent" if action.get("action") == "silent" else "dry_run"
        final_trace = tracer.finalize(
            outcome=outcome,
            planned_bubbles=bubbles,
            sent_bubbles=[],
            sticker_id=stk_id,
            reason="sandbox_simulate",
        )
        if record_trace and ctx.manager.epoch_for(bid) == epoch and ctx.reg.get(bid):
            try:
                obs = ctx.get_obs(bid)
                await asyncio.to_thread(obs.save_trace, final_trace)
            except Exception:
                pass

        via = action.get("via", "local")
        used_model = via == "model"
        return {
            "action": action,
            "used_model": used_model,
            "unavailable": bool(attempted and via == "unavailable"),
            "fallback": bool(attempted and via == "local"),
            "corpus_hits": corpus_hits[:5],
            "retrieval_meta": meta,
            "trace": final_trace.to_dict(),
        }

    return router
