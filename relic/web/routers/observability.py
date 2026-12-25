"""Real-time observability endpoints: message/event feed, decision traces, 24h metrics, and SSE live stream."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from relic.web.deps import WebContext


def build_observability_router(ctx: WebContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/bots/{bot_id}/metrics")
    async def get_metrics(bot_id: str) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        bus = ctx.manager.obs_hub.bus_for(bid)
        metrics = await asyncio.to_thread(obs.get_metrics_summary)
        return {
            "metrics": metrics,
            "runtime": bus.runtime_state(),
        }

    @router.get("/api/bots/{bot_id}/events")
    async def list_events(
        bot_id: str,
        limit: int = 200,
        kind: str = "",
        chat_key: str = "",
        q: str = "",
    ) -> dict[str, Any]:
        bid = bot_id.strip().lower()
        obs = ctx.get_obs(bid)
        events = await asyncio.to_thread(
            obs.list_events,
            limit=limit,
            kind=kind.strip(),
            chat_key=chat_key.strip(),
            query=q.strip(),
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
