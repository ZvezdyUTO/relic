"""Real-time observability endpoints: message/event feed, decision traces, 24h metrics, and SSE live stream."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from relic.domain.settings import compute_mention_suppression, effective_reply_policy
from relic.web.deps import WebContext


def _build_policy_status(ctx: WebContext, bid: str) -> dict[str, Any]:
    panel = ctx.get_panel(bid)
    obs = ctx.get_obs(bid)
    state_repo = obs._chat_repo
    _, st = panel.state()
    base_pol = dict(st.get("reply_policy") or {})
    group_pols = dict(st.get("group_policies") or {})
    base_interval = int(st.get("proactive_interval", 180))
    window_sec = int(base_pol.get("mention_suppress_window_min", 60)) * 60
    snap = state_repo.rate_snapshot(mention_window_sec=window_sec)
    by_chat_out: dict[str, Any] = {}
    chats = set(st.get("enabled_groups") or []) | set(snap.get("by_chat") or {})
    for cid in sorted(chats):
        eff_pol, eff_iv = effective_reply_policy(base_pol, group_pols, cid, base_interval)
        c_usage = (snap.get("by_chat") or {}).get(
            cid, {"chat_turns": 0, "chat_proactive_turns": 0, "chat_bubbles": 0, "recent_mentions": 0}
        )
        supp = compute_mention_suppression(c_usage["recent_mentions"], eff_iv, eff_pol)
        by_chat_out[cid] = {
            **c_usage,
            "suppression": supp,
            "limits": {
                "hourly_chat_turns": eff_pol.get("hourly_chat_turns", 0),
                "hourly_proactive_turns": eff_pol.get("hourly_proactive_turns", 0),
                "hourly_chat_bubbles": eff_pol.get("hourly_chat_bubbles", 0),
                "direct_reply_prob": eff_pol.get("direct_reply_prob", 1.0),
                "bubble_range": eff_pol.get("bubble_range", [2, 5]),
                "bubble_delay_range": eff_pol["bubble_delay_range"],
                "hourly_direct_exempt": eff_pol.get("hourly_direct_exempt", False),
            },
        }
    return {
        "global_turns": snap.get("global_turns", 0),
        "hourly_global_turns": int(base_pol.get("hourly_global_turns", 0)),
        "by_chat": by_chat_out,
    }


def build_observability_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bots/{bot_id}/metrics")
    async def get_metrics(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        bus = ctx.manager.obs_hub.bus_for(bid)
        metrics = await asyncio.to_thread(obs.get_metrics_summary)
        policy_status = await asyncio.to_thread(_build_policy_status, ctx, bid)
        return {
            "metrics": metrics,
            "runtime": bus.runtime_state(),
            "policy_status": policy_status,
        }

    @router.get("/api/bots/{bot_id}/events")
    async def list_events(
        bot_id: str,
        limit: int = 200,
        kind: str = "",
        chat_key: str = "",
        q: str = "",
        before_id: int | None = Query(default=None, gt=0, le=2**63 - 1),
    ) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        events = await asyncio.to_thread(
            obs.list_events,
            limit=limit,
            kind=kind.strip(),
            chat_key=chat_key.strip(),
            query=q.strip(),
            before_id=before_id,
        )
        return {"events": events}

    @router.get("/api/bots/{bot_id}/traces")
    async def list_traces(
        bot_id: str,
        limit: int = 60,
        chat_key: str = "",
        outcome: str = "",
        mode: str = "",
    ) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        traces = await asyncio.to_thread(
            obs.list_traces,
            limit=limit,
            chat_key=chat_key.strip(),
            outcome=outcome.strip(),
            mode=mode.strip(),
            include_stages=False,
        )
        return {"traces": traces}

    @router.get("/api/bots/{bot_id}/traces/{trace_id}")
    async def get_trace_detail(bot_id: str, trace_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        trace = await asyncio.to_thread(obs.get_trace, trace_id.strip())
        if not trace or trace.get("bot_id") != bid:
            raise HTTPException(status_code=404, detail="未找到该决策追踪记录")
        return {"trace": trace}

    @router.post("/api/bots/{bot_id}/observability/clear")
    async def clear_observability(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        await asyncio.to_thread(obs.clear_logs)
        return {"ok": True}

    @router.get("/api/bots/{bot_id}/stream")
    async def stream_bot_events(bot_id: str, request: Request) -> StreamingResponse:
        """Server-Sent Events live stream for incoming messages, active pipeline stages, and finished traces."""
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        bus = ctx.manager.obs_hub.bus_for(bid)

        async def _gen() -> Any:
            if bus.closed or not ctx.reg.get(bid):
                return
            q = bus.subscribe()
            try:
                metrics = await asyncio.to_thread(obs.get_metrics_summary)
                snapshot = {
                    "type": "snapshot",
                    "bot_id": bid,
                    "ts": time.time(),
                    "metrics": metrics,
                    "runtime": bus.runtime_state(),
                }
                yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                while True:
                    if bus.closed or await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        if ev is None:
                            break
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        if bus.closed or not ctx.reg.get(bid):
                            break
                        hb = {
                            "type": "heartbeat",
                            "bot_id": bid,
                            "ts": time.time(),
                            "runtime": bus.runtime_state(),
                        }
                        yield f"data: {json.dumps(hb, ensure_ascii=False)}\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    return router
