"""Sandbox simulator sharing the unified DecisionCoordinator and returning full DecisionTrace."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from relic.domain.models import OWNER_SPEAKER
from relic.domain.settings import DEFAULT_BUBBLE_DELAY_RANGE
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
        allow_tools_opt_in = body.get("allow_tools", False) is True
        expected_rev = body.get("expected_rev")
        if expected_rev is not None and type(expected_rev) is not int:
            return JSONResponse({"error": "角色设置版本号格式无效"}, status_code=400)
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

        # Coordinate snapshot read with per-bot lifecycle lock so sandbox cannot observe pre-reset state
        # during bot creation/recreation or deletion, then release the lock before model inference.
        async with ctx.manager.lock_for(bid):
            epoch = ctx.manager.epoch_for(bid)
            start_tool_epoch = ctx.manager.acp_pool.tool_epoch(bid)
            bot_card = ctx.reg.get(bid)
            if not bot_card:
                return JSONResponse({"error": "角色不存在或已删除"}, status_code=404)
            store = ctx.get_panel(bid)
            cfg = await asyncio.to_thread(store.snapshot, "sim")
        if ctx.manager.epoch_for(bid) != epoch or not ctx.reg.get(bid):
            return JSONResponse({"error": "角色已变更或已删除"}, status_code=409)
        if expected_rev is not None and cfg.get("rev") != expected_rev:
            return JSONResponse({"error": "角色设置已变更，请刷新后再试聊"}, status_code=409)
        # Sandbox never executes real Harness tools unless the request explicitly opts in for this turn.
        cfg = {
            **cfg,
            "_sandbox": True,
            "_tool_epoch": start_tool_epoch,
            "_tool_auth_check": lambda _snap=None: ctx.manager.epoch_for(bid) == epoch and bool(ctx.reg.get(bid)),
        }
        if not allow_tools_opt_in:
            cfg["allow_harness_tools"] = False
            cfg["harness_workspace"] = ""
        bot_name = bot_card["name"] if bot_card else "Relic"
        platform = bot_card["platform"] if bot_card else "onebot_v11"
        provider = ctx.reg.get_api_config if use_model else (lambda: {})
        eng = CharacterEngine(
            bot_name,
            provider,
            allow_models=use_model,
            acp_pool=ctx.manager.acp_pool if use_model else None,
            quota_breaker=ctx.manager.quota_breaker if use_model else None,
            monitor_bus=ctx.manager.model_bus if use_model else None,
        )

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
            reply_mode="ai" if cfg.get("reply_mode") == "ai" else "corpus",
        )
        tracer.record_context(window_count=len(rows), quoted_message=quoted_message)
        pol = dict(cfg.get("reply_policy") or {})
        tracer.record_policy(
            {
                "bubble_range": list(pol.get("bubble_range") or [2, 5]),
                "bubble_delay_range": list(pol.get("bubble_delay_range") or DEFAULT_BUBBLE_DELAY_RANGE),
                "direct_reply_prob": float(pol.get("direct_reply_prob", 1.0)),
                "hourly_direct_exempt": bool(pol.get("hourly_direct_exempt", False)),
            }
        )

        try:
            attempted = bool(eng.model)
            action, draft_rep, _critic, prepared = await DEFAULT_DECISION_COORDINATOR.run_turn(
                panel=store,
                engine=eng,
                rows=rows,
                direct=direct,
                bot_id=bid,
                chat_key="sim",
                config=cfg,
                options={"reply"},
                quoted_message=quoted_message,
                exclude_current=exclude_current,
                tracer=tracer,
            )
            corpus_hits = prepared.legacy_hits
            meta = prepared.summary.to_dict()
        finally:
            await eng.close()

        bubbles = list(action.get("bubbles") or [])
        items = list(action.get("items") or [])
        stk_id = str(action.get("id") or action.get("sticker_id") or "")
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
            "items": items,
            "tier": draft_rep.tier,
            "used_model": used_model,
            "unavailable": bool(attempted and via == "unavailable"),
            "fallback": bool(attempted and via == "local"),
            "corpus_hits": corpus_hits[:5],
            "retrieval_meta": meta,
            "trace": final_trace.to_dict(),
        }

    return router
