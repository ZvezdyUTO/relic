"""Group batching at the BotEngine boundary with a controlled clock and offline model responses."""

from __future__ import annotations

import asyncio
import os
import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.events import IncomingEvent
from relic.observability.bus import BotLiveBus
from relic.pipeline.decision.coordinator import CharacterEngine
from relic.runtime.bot_engine import BotEngine
from relic.runtime.room_state import MAX_PER_KIND, WINDOW_SECONDS
from relic.storage.chat_state_repo import TZ, ChatStateRepo
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp

GROUP = "111111"
OTHER = "222222"


class TestProactiveBatching(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.panel = CharacterPanel(root / "panel")
        self.panel.apply_import_atomic("seed", "txt", [("你好", "原话一", "A", 1)])
        rev, st = self.panel.state()
        st.update(live_reply=True, enabled_groups=[GROUP, OTHER], quiet_hours=[0, 0], proactive_interval=60)
        st["group_policies"] = {OTHER: {"proactive_interval": 120}}
        st["reply_policy"].update(bubble_range=[1, 1], mention_suppress_enabled=False)
        self.panel.save(rev, st)
        self.store = ChatStateRepo(":memory:")
        self.addCleanup(self.store.close)
        self.enterContext(patch.dict(os.environ, {"RELIC_PROACTIVE_GATE_MODEL": "gate"}, clear=True))
        self.complete = AsyncMock(return_value=fake_text_resp("否"))
        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self.complete)), close=AsyncMock()
        )
        self.enterContext(patch("relic.providers.openai_compat.make_openai_client", return_value=client))
        engine = CharacterEngine(
            "小测试", lambda: {"base_url": "https://api.test/v1", "api_key": "k", "chat_model": "main"}
        )
        self.addAsyncCleanup(engine.close)
        self.send = AsyncMock(return_value="sent")
        self.bus = BotLiveBus("bot")
        self.bot = BotEngine(
            self.store, engine, self.send, owner=None, self_id="10001", name=engine.name,
            live_bus=self.bus, rng=random.Random(1),
        )
        self.bot.panel = self.panel
        assert self.bot.obs is not None
        self.obs = self.bot.obs
        self.room = self.bot.rooms[GROUP]
        self.enterContext(patch("relic.runtime.bot_engine.DIRECT_DELAY", 0))
        self.clock = self.enterContext(patch("relic.runtime.bot_engine.time", wraps=time))
        self.start = int(time.time())
        self.clock.time.return_value = self.start
        self.timers: asyncio.Queue[tuple[float, asyncio.Event]] = asyncio.Queue()

        async def wait(deadline: float) -> None:
            release = asyncio.Event()
            self.timers.put_nowait((deadline, release))
            await release.wait()

        self.wait = self.enterContext(patch.object(self.bot, "_wait_proactive", side_effect=wait))

    async def asyncTearDown(self) -> None:
        self.bot.request_stop()
        for task in self.bot.jobs:
            task.cancel()
        await asyncio.gather(*self.bot.jobs, *self.bot.bg_jobs, return_exceptions=True)

    def receive(
        self, mid: str, *, chat: str = GROUP, direct: bool = False, text: str = "", reply_to: str | None = None
    ) -> None:
        self.assertTrue(self.bot.receive(IncomingEvent(
            platform="onebot_v11", self_id="10001", chat_type="group", chat_id=chat, chat_key=chat,
            message_id=mid, sender_id="77777", sender_name="群友", text=text or f"消息{mid}",
            mentioned_bot=direct, reply_to_id=reply_to,
        )))

    async def timer(self, expected: float, chat: str = GROUP) -> tuple[asyncio.Task, asyncio.Event]:
        deadline, release = await asyncio.wait_for(self.timers.get(), timeout=2)
        room = self.bot.rooms[chat]
        self.assertEqual(deadline, expected)
        self.assertEqual(room.proactive_deadline, expected)
        task = room.proactive_timer_task
        assert task is not None
        return task, release

    async def fire(self, timer: tuple[asyncio.Task, asyncio.Event], chat: str = GROUP) -> None:
        task, release = timer
        self.clock.time.return_value = self.bot.rooms[chat].proactive_deadline
        release.set()
        await asyncio.wait_for(task, timeout=2)

    async def mention(self, mid: str) -> None:
        before = self.bot.jobs.copy()
        self.receive(mid, direct=True)
        await asyncio.wait_for(asyncio.gather(*(self.bot.jobs - before)), timeout=2)

    def assert_empty_batch(self) -> None:
        self.assertIsNone(self.room.proactive_timer_task)
        self.assertEqual(self.room.proactive_deadline, 0)
        self.assertEqual(self.room.proactive_batch_count, 0)
        self.assertEqual(self.room.proactive_batch_items, [])
        self.assertIsNone(self.room.through)

    def assert_stored_blocked(self, mid: str, reason: str) -> None:
        self.assertEqual(self.store.parent(GROUP, mid), (mid, "群友", f"消息{mid}"))
        self.assert_empty_batch()
        self.assertIsNone(self.room.proactive_pending_seq)
        self.assertEqual(self.bus.runtime_state()["pending_rooms"], [])
        received = self.obs.list_events(kind="received")[0]
        self.assertEqual(received["message_id"], mid)
        self.assertEqual(received["detail"], {
            "disposition": "stored_proactive_blocked", "reason": reason, "mode": "live", "direct": False,
        })
        self.assertEqual(self.obs.list_events(kind="batch"), [])
        self.assertEqual(self.obs.list_events(kind="skip"), [])
        self.assertNotIn("skip_rate_limit", self.obs.get_metrics_summary()["by_chat"][GROUP])
        self.complete.assert_not_awaited()

    async def test_hourly_limits_only_store_context(self) -> None:
        limits = ("hourly_proactive_turns", "hourly_chat_turns", "hourly_global_turns", "hourly_chat_bubbles")
        self.store.record_rate_event(GROUP, "proactive_turn", ts=self.start)
        self.store.record_rate_event(OTHER, "direct_turn", ts=self.start)
        self.store.record_rate_event(GROUP, "bubble", ts=self.start)
        for reason in limits:
            with self.subTest(reason=reason):
                rev, st = self.panel.state()
                st["reply_policy"].update(dict.fromkeys(limits, 0))
                st["reply_policy"][reason] = 2 if reason == "hourly_global_turns" else 1
                self.panel.save(rev, st)
                self.receive(reason)
                self.assert_stored_blocked(reason, reason)

    async def test_quiet_at_arrival_or_deadline_only_stores_context(self) -> None:
        rev, st = self.panel.state()
        st["quiet_hours"] = [9, 23]
        self.panel.save(rev, st)
        for hour in (8, 22):
            with self.subTest(hour=hour):
                self.clock.time.return_value = datetime(2025, 1, 1, hour, 59, 30, tzinfo=TZ).timestamp()
                self.receive(str(hour))
                self.assert_stored_blocked(str(hour), "entered_quiet_hours")

    async def test_burst_forecast_preserves_live_window_and_allows_expiry_at_deadline(self) -> None:
        sent = [self.start + 61 - WINDOW_SECONDS] * MAX_PER_KIND
        self.room.proactive_sent = sent.copy()
        self.receive("full")
        self.assert_stored_blocked("full", "proactive_burst_limit")
        self.clock.time.return_value += 1
        self.receive("ready")
        await self.timer(self.start + 61)
        self.assertEqual(self.room.proactive_sent, sent)
        self.assertFalse(self.room.has_space(self.start + 1))

    async def test_hourly_expiry_by_deadline_allows_batch_with_stored_context(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"]["hourly_chat_turns"] = 1
        self.panel.save(rev, st)
        self.store.record_rate_event(GROUP, "direct_turn", ts=self.start + 61 - 3600)
        self.receive("full")
        self.assert_stored_blocked("full", "hourly_chat_turns")
        self.clock.time.return_value += 1
        self.assertEqual(self.store.hourly_usage(GROUP, self.start + 1)["chat_turns"], 1)
        self.receive("ready")
        timer = await self.timer(self.start + 61)
        pending, = self.bus.runtime_state()["pending_rooms"]
        self.assertEqual(pending["trigger_at"], self.start + 61)
        received = self.obs.list_events(kind="received")[0]
        self.assertEqual(received["detail"]["disposition"], "batched_proactive")
        self.assertEqual(received["detail"]["trigger_at"], self.start + 61)
        self.assertEqual(received["detail"]["batch_count"], 1)
        with patch.object(self.bot.engine, "decide_full_corpus", wraps=self.bot.engine.decide_full_corpus) as decide:
            await self.fire(timer)
        args, kwargs = decide.await_args
        rows = args[0] if args else kwargs["rows"]
        self.assertEqual([mid for mid, _, _ in rows], ["full", "ready"])
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["message_ids"], ["ready"])
        self.complete.assert_awaited_once()

    async def test_new_message_after_quiet_hours_uses_stored_context(self) -> None:
        rev, st = self.panel.state()
        st["quiet_hours"] = [9, 23]
        self.panel.save(rev, st)
        now = datetime(2025, 1, 1, 8, 59, tzinfo=TZ).timestamp()
        self.clock.time.return_value = now
        self.receive("quiet")
        self.assert_stored_blocked("quiet", "entered_quiet_hours")
        self.clock.time.return_value += 60
        self.receive("active")
        await self.fire(await self.timer(now + 120))
        self.complete.assert_awaited_once()
        event, = self.obs.list_events(kind="batch")
        detail = event["detail"]
        self.assertEqual(detail["message_ids"], ["active"])
        self.assertEqual((detail["context_count"], detail["context_batch_count"]), (2, 1))

    async def test_new_arrival_rechecks_global_limit_at_original_deadline(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"]["hourly_global_turns"] = 2
        self.panel.save(rev, st)
        # This turn expires between the original deadline (+60) and a fresh timer (+70).
        self.store.record_rate_event(GROUP, "direct_turn", ts=self.start + 65 - 3600)
        self.receive("one")
        task, _ = await self.timer(self.start + 60)
        self.store.record_rate_event(OTHER, "direct_turn", ts=self.start + 1)
        self.clock.time.return_value += 10
        self.receive("two")
        self.assert_stored_blocked("two", "hourly_global_turns")
        await asyncio.wait_for(task, timeout=2)

    async def test_rechecking_next_batch_does_not_cancel_current_selection(self) -> None:
        now = datetime(2025, 1, 1, 22, 58, tzinfo=TZ).timestamp()
        self.clock.time.return_value = now
        selecting = asyncio.Event()
        release_model = asyncio.Event()

        async def complete(*, model, **kwargs):
            if model == "gate":
                return fake_text_resp("是")
            selecting.set()
            await release_model.wait()
            return fake_text_resp("1: 原话一")

        self.complete.side_effect = complete
        self.receive("current")
        task, release = await self.timer(now + 60)
        self.clock.time.return_value += 60
        release.set()
        await asyncio.wait_for(selecting.wait(), timeout=2)
        self.receive("next")
        await self.timer(now + 120)
        rev, st = self.panel.state()
        st["quiet_hours"] = [9, 23]
        self.panel.save(rev, st)
        self.bot.reschedule_proactive_rooms()
        self.assert_empty_batch()
        self.assertEqual(self.bus.runtime_state()["pending_rooms"], [])
        release_model.set()
        await asyncio.wait_for(task, timeout=2)
        self.send.assert_awaited_once()
        self.assertTrue(self.store.answered(GROUP, "current"))
        self.assertFalse(self.store.answered(GROUP, "next"))

    async def test_send_filling_hourly_quota_clears_next_batch_on_watermark_advance(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"]["hourly_proactive_turns"] = 1
        self.panel.save(rev, st)
        self.complete.side_effect = [fake_text_resp("是"), fake_text_resp("1: 原话一")]
        sending = asyncio.Event()
        release_send = asyncio.Event()

        async def send(*args):
            sending.set()
            await release_send.wait()
            return "sent"

        self.send.side_effect = send
        self.receive("current")
        task, release = await self.timer(self.start + 60)
        self.clock.time.return_value += 60
        release.set()
        await asyncio.wait_for(sending.wait(), timeout=2)
        self.receive("next")
        await self.timer(self.start + 120)
        self.clock.time.return_value += 5
        release_send.set()
        await asyncio.wait_for(task, timeout=2)
        self.assert_empty_batch()
        self.assertEqual(self.bus.runtime_state()["pending_rooms"], [])
        self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start + 65)
        self.assertTrue(self.store.answered(GROUP, "current"))
        self.assertFalse(self.store.answered(GROUP, "next"))
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["message_ids"], ["current"])
        self.assertEqual(self.obs.list_events(kind="skip"), [])

    async def test_blocked_proactive_does_not_prevent_exempt_direct(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"].update(hourly_chat_turns=1, hourly_direct_exempt=True)
        self.panel.save(rev, st)
        self.store.record_rate_event(GROUP, "direct_turn", ts=self.start)
        self.receive("plain")
        self.assert_stored_blocked("plain", "hourly_chat_turns")
        self.complete.return_value = fake_text_resp("1: 原话一")
        await self.mention("direct")
        self.send.assert_awaited_once()
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["trigger"], "direct")
        self.assertEqual(event["detail"]["message_ids"], ["direct"])

    async def test_resolved_non_bot_quote_obeys_preflight(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"]["hourly_chat_turns"] = 1
        self.panel.save(rev, st)
        self.store.record_rate_event(GROUP, "direct_turn", ts=self.start)
        parent = {"mid": "old", "uid": "12345", "speaker": "群友", "text": "旧消息"}
        with patch.object(self.bot, "_resolve_unknown_parent", return_value=parent) as resolve:
            self.receive("reply", reply_to="old")
            await asyncio.wait_for(asyncio.gather(*self.bot.jobs), timeout=2)
        resolve.assert_awaited_once()
        self.assert_empty_batch()
        self.assertEqual(self.bus.runtime_state()["pending_rooms"], [])
        received, = self.obs.list_events(kind="received")
        self.assertEqual(received["detail"]["disposition"], "resolving_quote")
        self.complete.assert_not_awaited()

    async def test_first_message_anchors_single_timer_and_one_gate_for_the_whole_batch(self) -> None:
        self.receive("0")
        timer = await self.timer(self.start + 60)
        for i in range(1, 55):
            self.clock.time.return_value = self.start + i
            self.receive(str(i))
            self.assertIs(self.room.proactive_timer_task, timer[0])
        self.assertEqual(self.room.proactive_batch_count, 55)
        self.assertEqual(len(self.room.proactive_batch_items), 50)
        self.assertEqual(self.room.proactive_deadline, self.start + 60)
        self.complete.assert_not_awaited()
        await self.fire(timer)
        self.wait.assert_awaited_once()
        self.complete.assert_awaited_once()
        self.assert_empty_batch()
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 60)
        self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start + 60)
        event, = self.obs.list_events(kind="batch")
        trace, = self.obs.list_traces(include_stages=True)
        self.assertEqual(trace["trigger_mid"], "54")
        self.assertEqual(trace["outcome"], "silent")
        self.assertEqual(trace["stages"]["select"]["tier"], "proactive_gate")
        self.assertEqual(event["trace_id"], trace["trace_id"])
        detail = event["detail"]
        self.assertEqual(trace["stages"]["batch"], detail)
        self.assertEqual(detail["trigger"], "proactive")
        self.assertEqual(event["summary"], "定时判断 · 打包 55 条")
        self.assertEqual((detail["count"], detail["buffered_count"]), (55, 55))
        self.assertEqual((detail["context_count"], detail["context_batch_count"]), (30, 30))
        self.assertEqual(detail["message_ids"], [str(i) for i in range(35, 55)])
        received = self.obs.list_events(kind="received")
        self.assertEqual(len(received), 55)
        self.assertEqual(received[0]["trace_id"], trace["trace_id"])
        self.assertEqual(detail["messages"], [f"群友: 消息{i}" for i in range(35, 55)])
        self.assertEqual((detail["interval_sec"], detail["window_sec"]), (60, 60))
        self.assertEqual(detail["watermark_ts"], self.start + 60)
        self.assertTrue(detail["watermark_reset"])
        self.assertEqual(detail["mode"], "live")
        self.clock.time.return_value += 1
        self.receive("55")
        await self.timer(self.start + 121)
        self.complete.assert_awaited_once()

    async def test_primary_silence_advances_watermark_and_next_message_waits(self) -> None:
        self.complete.side_effect = [fake_text_resp("是"), fake_text_resp("沉默")]
        self.receive("1")
        await self.fire(await self.timer(self.start + 60))
        trace, = self.obs.list_traces(include_stages=True)
        self.assertEqual(trace["outcome"], "silent")
        self.assertEqual(trace["stages"]["select"]["attempts"][-1]["status"], "explicit_silent")
        self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start + 60)
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 60)
        self.assertEqual(self.store.hourly_usage(GROUP)["chat_turns"], 0)
        self.clock.time.return_value += 10
        self.receive("2")
        await self.timer(self.start + 130)
        self.assertEqual(self.complete.await_count, 2)
        self.send.assert_not_awaited()

    async def test_arrival_during_selection_keeps_current_turn_and_reschedules_next_from_send(self) -> None:
        selecting = asyncio.Event()
        release_model = asyncio.Event()

        async def complete(*, model, **kwargs):
            if model == "gate":
                return fake_text_resp("是")
            selecting.set()
            await release_model.wait()
            return fake_text_resp("1: 原话一")

        self.complete.side_effect = complete
        sub = self.bus.subscribe()
        self.receive("1")
        task, release = await self.timer(self.start + 60)
        self.clock.time.return_value = self.start + 60
        release.set()
        await asyncio.wait_for(selecting.wait(), timeout=2)
        active, = self.bus.runtime_state()["active_workers"]
        batch, = self.obs.list_events(kind="batch")
        self.assertEqual(active["batch"], batch["detail"])
        frames = []
        while not sub.empty():
            frames.append(sub.get_nowait())
        self.bus.unsubscribe(sub)
        stages = [frame for frame in frames if frame["type"] == "stage"]
        self.assertTrue(stages)
        for frame in stages:
            self.assertEqual(frame["batch"], active["batch"])
        self.clock.time.return_value += 1
        self.receive("2")
        initial, _ = await self.timer(self.start + 121)
        self.clock.time.return_value += 8
        release_model.set()
        await asyncio.wait_for(task, timeout=2)
        self.send.assert_awaited_once()
        self.assertTrue(self.store.answered(GROUP, "1"))
        self.assertFalse(self.store.answered(GROUP, "2"))
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 69)
        self.assertEqual(self.room.proactive_batch_items, [("2", "群友", "消息2")])
        replacement = await self.timer(self.start + 129)
        self.assertTrue(initial.done())
        self.complete.side_effect = None
        await self.fire(replacement)
        self.assertEqual(self.complete.await_count, 3)
        self.assert_empty_batch()
        self.send.assert_awaited_once()
        newest, first = self.obs.list_events(kind="batch")
        self.assertNotEqual(newest["trace_id"], first["trace_id"])
        self.assertEqual(first["detail"], active["batch"])
        self.assertEqual(newest["detail"]["message_ids"], ["2"])
        self.assertEqual(newest["detail"]["context_batch_count"], 1)

    async def test_accepted_direct_consumes_buffer_and_resets_watermark(self) -> None:
        self.complete.return_value = fake_text_resp("1: 原话一")
        self.receive("1")
        task, _ = await self.timer(self.start + 60)
        self.receive("2")
        self.clock.time.return_value += 12
        await self.mention("3")
        self.assertTrue(task.done())
        self.assert_empty_batch()
        self.complete.assert_awaited_once()
        self.send.assert_awaited_once()
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 12)
        self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start + 12)
        event, = self.obs.list_events(kind="batch")
        trace, = self.obs.list_traces(include_stages=True)
        self.assertEqual(trace["trigger_mid"], "3")
        self.assertEqual(event["trace_id"], trace["trace_id"])
        detail = event["detail"]
        self.assertEqual(trace["stages"]["batch"], detail)
        self.assertEqual(detail["trigger"], "direct")
        self.assertEqual(event["summary"], "@ / 引用判断 · 打包 3 条")
        self.assertEqual((detail["count"], detail["buffered_count"]), (3, 2))
        self.assertEqual((detail["context_count"], detail["context_batch_count"]), (3, 3))
        self.assertEqual(detail["message_ids"], ["1", "2", "3"])
        self.assertEqual(detail["messages"], ["群友: 消息1", "群友: 消息2", "群友: 消息3"])
        self.assertEqual((detail["interval_sec"], detail["window_sec"]), (60, 12))
        self.assertEqual(detail["watermark_ts"], self.start + 12)
        self.assertTrue(detail["watermark_reset"])
        self.assertEqual(detail["mode"], "live")
        self.receive("4")
        await self.timer(self.start + 72)

    async def test_rejected_directs_leave_the_original_timer_batch_and_watermark_intact(self) -> None:
        self.store.record_proactive_watermark(GROUP, self.start - 5)
        self.receive("1")
        timer = await self.timer(self.start + 60)
        watermark = self.room.proactive_watermark_ts
        for reason in ("direct_prob_skip", "bot_peer_blocked", "hourly_chat_turns"):
            with self.subTest(reason=reason):
                rev, st = self.panel.state()
                st["reply_policy"]["direct_reply_prob"] = 0.0 if reason == "direct_prob_skip" else 1.0
                st["bot_peers"]["accounts"] = ["77777"] if reason == "bot_peer_blocked" else []
                st["bot_peers"]["hourly_limit"] = 0
                if reason == "hourly_chat_turns":
                    self.store.record_rate_event(GROUP, "direct_turn")
                    st["reply_policy"]["hourly_chat_turns"] = 1
                self.panel.save(rev, st)
                self.clock.time.return_value += 2
                await self.mention(reason)
                trace = next(t for t in self.obs.list_traces(include_stages=True) if t["trigger_mid"] == reason)
                self.assertEqual(trace["stages"]["policy"]["decision"], reason)
                self.assertNotIn("batch", trace["stages"])
                self.assertEqual(self.obs.list_events(kind="batch"), [])
                self.assertIs(self.room.proactive_timer_task, timer[0])
                self.assertFalse(timer[0].done())
                self.assertEqual(self.room.proactive_deadline, self.start + 60)
                self.assertEqual(self.room.proactive_batch_count, 1)
                self.assertEqual(self.room.proactive_batch_items, [("1", "群友", "消息1")])
                self.assertEqual(self.room.proactive_watermark_ts, watermark)
                self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start - 5)
                self.complete.assert_not_awaited()
        rev, st = self.panel.state()
        st["reply_policy"]["hourly_chat_turns"] = 10
        self.panel.save(rev, st)
        await self.fire(timer)
        self.complete.assert_awaited_once()
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["messages"], ["群友: 消息1"])

    async def test_timer_ready_on_same_tick_waits_for_direct_rejection(self) -> None:
        rev, st = self.panel.state()
        st["reply_policy"]["direct_reply_prob"] = 0
        self.panel.save(rev, st)
        self.receive("plain")
        task, fire = await self.timer(self.start + 60)
        self.clock.time.return_value += 60
        # Queue the timer first. The direct coroutine has not started when the timer wakes.
        fire.set()
        self.receive("blocked", direct=True)
        await asyncio.wait_for(task, timeout=2)
        self.complete.assert_awaited_once()
        self.assert_empty_batch()
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["trigger"], "proactive")
        self.assertEqual(event["detail"]["messages"], ["群友: 消息plain"])
        self.assertEqual(self.bus.runtime_state()["pending_rooms"], [])

    async def test_direct_large_packet_keeps_latest_context_and_other_room_timer(self) -> None:
        self.receive("other", chat=OTHER)
        other_timer, _ = await self.timer(self.start + 120, OTHER)
        for i in range(40):
            self.receive(str(i))
        await self.timer(self.start + 60)
        self.complete.return_value = fake_text_resp("1: 原话一")
        with patch.object(self.bot.engine, "decide_full_corpus", wraps=self.bot.engine.decide_full_corpus) as decide:
            await self.mention("direct")
        args, kwargs = decide.await_args
        rows = args[0] if args else kwargs["rows"]
        self.assertEqual([mid for mid, _, _ in rows], [str(i) for i in range(11, 40)] + ["direct"])
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["count"], 41)
        self.assertEqual(event["detail"]["context_count"], 30)
        self.assertEqual(event["detail"]["context_batch_count"], 30)
        self.assertEqual(event["detail"]["message_ids"], [str(i) for i in range(21, 40)] + ["direct"])
        self.assertEqual(len(event["detail"]["messages"]), 20)
        self.assertIs(self.bot.rooms[OTHER].proactive_timer_task, other_timer)
        self.assertEqual(self.bot.rooms[OTHER].proactive_watermark_ts, 0)
        self.assertEqual(self.store.last_proactive_watermark(OTHER), 0)

    async def test_batch_context_excludes_history_and_filtered_rows_from_packet_count(self) -> None:
        self.store.add("old", GROUP, "群友", "同样的正文", ts=self.start - 1)
        self.receive("one", text="同样的正文")
        timer = await self.timer(self.start + 60)
        self.receive("ignored", text="https://example.com")
        self.receive("two", text="甲" * 150)
        await self.fire(timer)
        event, = self.obs.list_events(kind="batch")
        detail = event["detail"]
        self.assertEqual(detail["message_ids"], ["one", "two"])
        self.assertEqual(detail["messages"][-1], "群友: " + "甲" * 100)
        self.assertEqual((detail["count"], detail["context_batch_count"], detail["context_count"]), (2, 2, 3))

    async def test_evicted_batch_ids_do_not_produce_a_false_exact_count(self) -> None:
        for i in range(51):
            self.receive(str(i))
        timer = await self.timer(self.start + 60)
        # An older arrival can sort into the recent window when the platform clock is out of order.
        with patch.object(self.store, "recent", return_value=[("0", "群友", "消息0"), ("50", "群友", "消息50")]):
            await self.fire(timer)
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["detail"]["count"], 51)
        self.assertEqual(event["detail"]["context_count"], 2)
        self.assertIsNone(event["detail"]["context_batch_count"])

    async def test_timer_quota_skip_has_no_fabricated_trace_or_watermark(self) -> None:
        self.receive("one")
        timer = await self.timer(self.start + 60)
        self.receive("two")
        with patch.object(self.store, "can_interject", return_value=False):
            await self.fire(timer)
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["trace_id"], "")
        self.assertEqual(event["message_id"], "two")
        detail = event["detail"]
        self.assertTrue(detail["skipped"])
        self.assertEqual(detail["reason"], "proactive_cooldown")
        self.assertEqual(detail["message_ids"], ["one", "two"])
        self.assertEqual((detail["count"], detail["context_count"], detail["context_batch_count"]), (2, 0, 0))
        self.assertFalse(detail["watermark_reset"])
        self.assertIsNone(detail["watermark_ts"])
        self.assertEqual(self.store.last_proactive_watermark(GROUP), 0)
        self.assertEqual(self.obs.list_events(kind="skip"), [])
        self.assertEqual(self.obs.list_traces(), [])
        self.complete.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_skipped_batch_distinguishes_inactive_hours_and_burst_cap(self) -> None:
        self.receive("one")
        timer = await self.timer(self.start + 60)
        hour = datetime.fromtimestamp(self.start + 60, TZ).hour
        rev, st = self.panel.state()
        st["quiet_hours"] = [(hour + 1) % 24, (hour + 2) % 24]
        self.panel.save(rev, st)
        await self.fire(timer)
        rev, st = self.panel.state()
        st["quiet_hours"] = [0, 0]
        self.panel.save(rev, st)
        self.receive("two")
        timer = await self.timer(self.start + 120)
        self.room.proactive_sent = [self.start + 61] * MAX_PER_KIND
        await self.fire(timer)
        events = self.obs.list_events(kind="batch")
        self.assertEqual([e["detail"]["reason"] for e in events],
                         ["proactive_burst_limit", "entered_quiet_hours"])
        self.complete.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_hourly_skip_preserves_dry_run_trace_and_single_skip_event(self) -> None:
        rev, st = self.panel.state()
        st.update(live_reply=False, dry_run_in_observe=True)
        st["reply_policy"]["hourly_chat_turns"] = 1
        self.panel.save(rev, st)
        self.receive("one")
        timer = await self.timer(self.start + 60)
        self.store.record_rate_event(GROUP, "direct_turn", ts=self.start + 1)
        await self.fire(timer)
        event, = self.obs.list_events(kind="batch")
        skip, = self.obs.list_events(kind="skip")
        trace, = self.obs.list_traces(include_stages=True)
        self.assertEqual(event["trace_id"], skip["trace_id"])
        self.assertEqual(event["trace_id"], trace["trace_id"])
        self.assertEqual(event["detail"], trace["stages"]["batch"])
        self.assertEqual(event["detail"]["reason"], "hourly_chat_turns")
        self.assertTrue(event["detail"]["skipped"])
        self.assertEqual(trace["outcome"], "skipped")
        self.assertEqual(self.room.proactive_watermark_ts, 0)
        self.complete.assert_not_awaited()

    async def test_group_deadlines_are_independent_and_stop_only_clears_its_own_batch(self) -> None:
        self.store.record_proactive_watermark(GROUP, self.start + 10)
        self.receive("1")
        task, _ = await self.timer(self.start + 70)
        self.receive("2", chat=OTHER)
        other_timer = await self.timer(self.start + 120, OTHER)
        self.receive("3", direct=True, text="别说了")
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
        self.assert_empty_batch()
        self.assertEqual(self.store.last_proactive_watermark(GROUP), self.start + 10)
        self.assertIs(self.bot.rooms[OTHER].proactive_timer_task, other_timer[0])
        await self.fire(other_timer, OTHER)
        self.complete.assert_awaited_once()
        event, = self.obs.list_events(kind="batch")
        self.assertEqual(event["chat_key"], OTHER)
        self.assertEqual(event["detail"]["messages"], ["群友: 消息2"])
        self.assertEqual(self.store.last_proactive_watermark(OTHER), self.start + 120)

    async def test_observe_dry_run_uses_memory_only_even_for_mentions_and_resolved_quotes(self) -> None:
        rev, st = self.panel.state()
        st.update(live_reply=False, dry_run_in_observe=True)
        self.panel.save(rev, st)
        self.complete.side_effect = [fake_text_resp(text) for text in ("1: 原话一", "是", "1: 原话一", "1: 原话一")]
        self.receive("1")
        await self.timer(self.start + 60)
        await self.mention("2")
        self.assertEqual(self.room.proactive_watermark_ts, self.start)
        self.receive("3")
        await self.fire(await self.timer(self.start + 60))
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 60)
        self.clock.time.return_value += 5
        parent = {"mid": "old", "uid": "10001", "speaker": "机器人", "text": "旧消息"}
        with patch.object(self.bot, "_resolve_unknown_parent", return_value=parent):
            self.receive("4", reply_to="old")
            while self.bot.jobs:
                await asyncio.wait_for(asyncio.gather(*self.bot.jobs), timeout=2)
        self.assertEqual(self.room.proactive_watermark_ts, self.start + 65)
        self.send.assert_not_awaited()
        self.assertEqual(self.store.db.execute("SELECT * FROM rate_events").fetchall(), [])
        traces = self.obs.list_traces(include_stages=True)
        self.assertEqual({trace["trigger_mid"] for trace in traces}, {"2", "3", "4"})
        for trace in traces:
            self.assertEqual(trace["outcome"], "dry_run")
            self.assertEqual(trace["stages"]["batch"]["mode"], "observe_dry_run")
            self.assertFalse(self.store.answered(GROUP, trace["trigger_mid"]))
