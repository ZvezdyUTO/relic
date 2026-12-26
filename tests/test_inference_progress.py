"""Progress is recoverable from snapshots and traces without storing model deltas."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.pipeline import CriticReport, DraftDecision, TurnContext
from relic.observability.bus import BotLiveBus
from relic.observability.tracer import MAX_PROGRESS, TurnTraceBuilder
from relic.pipeline.decision.catalog import build_corpus_catalog, build_sticker_catalog
from relic.pipeline.decision.selector import FullCorpusSelector
from relic.providers.cli_harness import _StreamProgress
from relic.runtime.bot_engine import BotEngine
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp


class TestInferenceProgress(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_snapshots_keep_first_chunk_and_terminal_result(self) -> None:
        bus = BotLiveBus("bot")
        sub = bus.subscribe()
        tracer = TurnTraceBuilder(
            bot_id="bot", platform="onebot_v11", chat_key="123", trigger_speaker="群友", bus=bus,
            trigger_uid="12345", trigger_mid="abc",
        )
        tracer.mark_stage("preparing")
        tracer.selection_progress("main", "尝试 primary 层推理…")
        tracer.selection_progress("main", "模型深度思考中…")
        tracer.selection_progress("main", "未登记的原始模型输出")
        first = sub.get_nowait()
        self.assertEqual(len(first["progress"]), 1)
        self.assertEqual(first["trigger_speaker"], "群友")
        self.assertEqual(first["trigger_uid"], "12345")
        for i in range(1, MAX_PROGRESS * 2):
            tracer.selection_progress("main", f"正在生成回复（已输出 {i} 字）…")
        snap = bus.runtime_state()["active_workers"][0]
        self.assertEqual(snap["trigger_mid"], "abc")
        self.assertEqual(snap["progress"][-1]["chars"], MAX_PROGRESS * 2 - 1)
        self.assertEqual(len(snap["progress"]), MAX_PROGRESS)
        self.assertNotIn("未登记", json.dumps(snap, ensure_ascii=False))
        tracer.mark_stage("verifying")
        trace = tracer.finalize(outcome="preempted")
        self.assertEqual(bus.runtime_state()["active_workers"], [])
        saved = trace.stages["progress"]
        self.assertEqual(saved[3]["chars"], 1)
        self.assertEqual(saved[-1]["event"], "done")
        self.assertEqual(saved[-1]["at_ms"], trace.elapsed_ms)
        self.assertEqual(snap["progress"][-1]["event"], "output")
        self.assertEqual(len(saved), MAX_PROGRESS)

    async def test_retry_and_stream_signal_redaction(self) -> None:
        async def complete(**kw):
            if kw["model"] == "alpha":
                raise TimeoutError("不可记录的错误正文")
            progress = _StreamProgress(kw["on_progress"])
            for kind, content in (("thinking", "不可记录的思考"), ("agent_response", "输入")):
                progress.report({
                    "event": "step_update",
                    "step_update": {"step_type": kind, "text_delta": content},
                })
            return "回复1：\n1: 见过一次"

        specs = [
            {"model": model, "tier": tier, "pool": tier, "kind": "cli_harness", "timeout": 5,
             "fast_mode": False, "client": SimpleNamespace(complete=complete)}
            for model, tier in [("alpha", "primary"), ("beta", "backup")]
        ]
        gateway = SimpleNamespace(
            tier_specs=lambda: specs,
            quota_breaker=SimpleNamespace(is_open=lambda pool: (False, 0, "")),
        )
        tracer = TurnTraceBuilder(bot_id="b", platform="onebot_v11", chat_key="123")
        draft = await FullCorpusSelector(gateway).select_from_catalog(
            TurnContext("b", "测试", "123", [("m1", "群友", "见过吗？")], direct=True, min_bubbles=1),
            build_corpus_catalog(["见过一次"]),
            build_sticker_catalog({}),
            on_progress=tracer.selection_progress,
        )
        self.assertEqual(draft.bubbles, ["见过一次"])
        history = tracer.trace.stages["progress"]
        self.assertEqual(
            [p["event"] for p in history],
            ["request", "failure", "request", "thinking", "output", "response"],
        )
        self.assertEqual(history[2]["tier"], "backup")
        self.assertEqual(history[2]["model"], "beta")
        self.assertEqual(history[2]["attempt"], 2)
        self.assertEqual(history[4]["chars"], 2)
        self.assertNotIn("不可记录", json.dumps(history, ensure_ascii=False))
        self.assertNotIn("见过一次", json.dumps(history, ensure_ascii=False))

    async def test_nonstreaming_request_has_no_synthetic_first_chunk_or_raw_preview(self) -> None:
        spec = {"model": "api", "tier": "primary", "pool": "primary", "timeout": 5,
                "fast_mode": False, "client": object()}
        gateway = SimpleNamespace(
            tier_specs=lambda: [spec],
            quota_breaker=SimpleNamespace(is_open=lambda pool: (False, 0, "")),
            create_text_completion=AsyncMock(return_value=fake_text_resp("<think>隐私思考</think>无效回复")),
        )
        tracer = TurnTraceBuilder(bot_id="b", platform="onebot_v11", chat_key="123")
        draft = await FullCorpusSelector(gateway).select_from_catalog(
            TurnContext("b", "测试", "123", [("m1", "群友", "见过吗？")], direct=False),
            build_corpus_catalog(["见过一次"]),
            build_sticker_catalog({}),
            on_progress=tracer.selection_progress,
        )
        tracer.record_selection(draft)
        trace = tracer.finalize(outcome="silent")
        self.assertEqual(
            [p["event"] for p in trace.stages["progress"]],
            ["request", "response", "failure", "done"],
        )
        self.assertNotIn("隐私思考", json.dumps(trace.to_dict(), ensure_ascii=False))

    async def test_concurrent_receive_links_only_same_room_and_preserves_queue(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        bus = BotLiveBus("bot")
        sub = bus.subscribe()

        async def decide(rows, direct, **kw):
            kw["on_progress"]("model", "尝试 primary 层推理…")
            if rows[-1][0] == "a":
                entered.set()
                await release.wait()
            return {"action": "silent"}, DraftDecision(action="silent"), CriticReport()

        def message(mid, group_id=111111):
            return {
                "post_type": "message", "message_type": "group", "self_id": 10001,
                "group_id": group_id, "user_id": 501, "message_id": mid,
                "message": [{"type": "at", "data": {"qq": "10001"}},
                            {"type": "text", "data": {"text": f"你好 {mid}"}}],
            }

        with tempfile.TemporaryDirectory() as td, patch("relic.runtime.bot_engine.DIRECT_DELAY", 0):
            panel = CharacterPanel(Path(td))
            rev, state = panel.state()
            state.update(enabled_groups=["111111", "222222"], live_reply=True)
            panel.save(rev, state)
            store = ChatStateRepo(Path(td) / "state.db")
            engine = SimpleNamespace(name="测试", model="model", decide_full_corpus=decide)
            bot = BotEngine(store, engine, None, owner="9", self_id="10001", name="测试", bot_id="bot", live_bus=bus)
            bot.panel = panel
            try:
                bot.receive(message("a"))
                await asyncio.wait_for(entered.wait(), timeout=3)
                active = bus.runtime_state()["active_workers"][0]
                bot.receive(message("b"))
                bot.receive(message("c", 222222))
                bot.receive(message("d", 333333))
                async with asyncio.timeout(3):
                    while True:
                        event = await sub.get()
                        if event.get("stage") == "queued":
                            break
                release.set()
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))
                entries = {ev["message_id"]: ev for ev in bot.obs.list_events(kind="received")}
                self.assertEqual(set(entries), {"a", "b", "c"})
                self.assertEqual(entries["b"]["detail"]["during_trace_ids"], [active["trace_id"]])
                self.assertNotIn("during_trace_ids", entries["c"]["detail"])
                trace = bot.obs.get_trace(entries["b"]["trace_id"])
                self.assertEqual(trace["started_at"], event["started_at"])
                self.assertEqual(trace["stages"]["progress"][0]["stage"], "queued")
                self.assertEqual(trace["outcome"], "silent")
                self.assertEqual(bus.runtime_state()["active_workers"], [])
                self.assertFalse(bot.rooms["111111"].active_trace_id)
            finally:
                release.set()
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs), return_exceptions=True)
                bot.obs.close()
                store.close()
