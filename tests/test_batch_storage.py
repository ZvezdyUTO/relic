"""Long proactive cooldowns, persistent watermarks and pending batch telemetry."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relic.domain.settings import (
    MAX_PROACTIVE_INTERVAL_SECONDS,
    compute_mention_suppression,
    normalize_settings,
    validate_settings,
)
from relic.observability.bus import BotLiveBus
from relic.observability.tracer import TurnTraceBuilder
from relic.storage.chat_state_repo import ChatStateRepo


class TestBatchSettings(unittest.TestCase):
    def test_global_and_group_intervals(self) -> None:
        self.assertEqual(MAX_PROACTIVE_INTERVAL_SECONDS, 604800)
        for value in (0, 30, 86401, 604800):
            with self.subTest(value=value):
                settings = {"proactive_interval": value, "group_policies": {"12345": {"proactive_interval": value}}}
                for result in (validate_settings(settings, set()), normalize_settings(settings, strict=True)):
                    self.assertEqual(result["proactive_interval"], value)
                    self.assertEqual(result["group_policies"], settings["group_policies"])
        for value in (-1, 29, 604801, True, 30.5):
            with self.subTest(value=value):
                global_policy = {"proactive_interval": value}
                group_policy = {"group_policies": {"12345": global_policy}}
                for policy in (global_policy, group_policy):
                    with self.assertRaises(ValueError):
                        validate_settings(policy, set())
                self.assertEqual(normalize_settings(global_policy)["proactive_interval"], 180)
                self.assertEqual(normalize_settings(group_policy)["group_policies"], {})

    def test_mention_suppression_never_shortens_a_long_interval(self) -> None:
        self.assertEqual(compute_mention_suppression(3, 100000)["effective_interval"], 150000)
        self.assertEqual(compute_mention_suppression(99, 100000)["effective_interval"], 604800)
        self.assertEqual(compute_mention_suppression(99, 700000)["effective_interval"], 700000)


class TestProactiveWatermark(unittest.TestCase):
    def test_watermark_survives_restart_without_spending_hourly_quota(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.db"
            store = ChatStateRepo(path)
            ts = 1_800_000_000.5
            try:
                self.assertEqual(store.last_proactive_watermark("a"), 0)
                for stamp in (ts - 10, ts, ts, ts - 1):
                    store.record_proactive_watermark("a", ts=stamp)
                store.record_proactive_watermark("b", ts=ts + 10)
                self.assertEqual(
                    store.db.execute("SELECT chat, kind, count, ts FROM rate_events ORDER BY chat").fetchall(),
                    [("a", "proactive_watermark", 1, ts), ("b", "proactive_watermark", 1, ts + 10)],
                )
                self.assertEqual(store.rate_snapshot(now=ts + 20), {"global_turns": 0, "by_chat": {}})
                self.assertFalse(any(store.hourly_usage("a", now=ts + 20).values()))
            finally:
                store.close()

            store = ChatStateRepo(path)
            try:
                self.assertEqual(store.last_proactive_watermark("a"), ts)
                self.assertFalse(store.can_interject("a", ts + 604799, False, 604800, (0, 0)))
                self.assertTrue(store.can_interject("a", ts + 604800, False, 604800, (0, 0)))
                self.assertTrue(store.can_interject("a", ts + 1, True, 604800, (0, 0)))
                self.assertTrue(store.can_interject("c", ts + 1, False, 604800, (0, 0)))
            finally:
                store.close()

    def test_latest_proactive_message_or_watermark_wins(self) -> None:
        store = ChatStateRepo(":memory:")
        self.addCleanup(store.close)
        store.add("a", "g", "bot", "reply", proactive=True, ts=100)
        store.add("b", "g", "bot", "reaction", proactive=True, ts=200)
        store.db.execute("UPDATE messages SET reaction_to='a' WHERE mid='b'")
        store.add("c", "g", "bot", "direct", ts=300)
        self.assertEqual(store.last_proactive_watermark("g"), 100)
        store.record_proactive_watermark("g", ts=99)
        self.assertEqual(store.last_proactive_watermark("g"), 100)
        self.assertFalse(store.can_interject("g", 129, False, 30, (0, 0)))
        self.assertTrue(store.can_interject("g", 130, False, 30, (0, 0)))
        store.record_proactive_watermark("g", ts=110)
        self.assertEqual(store.last_proactive_watermark("g"), 110)

    def test_only_watermarks_are_retained_for_a_week(self) -> None:
        store = ChatStateRepo(":memory:")
        self.addCleanup(store.close)
        store.record_rate_event("g", "proactive_turn", ts=100)
        store.record_proactive_watermark("g", ts=100)
        store.record_rate_event("g", "bubble", ts=100 + 86401)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM rate_events WHERE kind='proactive_turn'").fetchone()[0], 0)
        store.record_rate_event("g", "mention", ts=100 + 604800)
        self.assertEqual(store.last_proactive_watermark("g"), 100)
        store.record_rate_event("g", "mention", ts=101 + 604800)
        self.assertEqual(store.last_proactive_watermark("g"), 0)


class TestBatchTelemetry(unittest.TestCase):
    @patch("relic.observability.bus.time.time", return_value=100.0)
    def test_pending_snapshots_on_changes_only(self, _clock) -> None:
        bus = BotLiveBus("bot")
        self.addCleanup(bus.close)
        q = bus.subscribe()
        older = bus.set_pending_room("a", direct=True, trigger_at=90)
        first = q.get_nowait()
        self.assertEqual(first["type"], "pending")
        self.assertEqual(first["pending_rooms"], [{
            "chat_key": "a", "chat_name": "a", "direct": True, "remaining_sec": 0,
            "trigger_at": 90, "pending_count": 1, "interval_sec": 0, "preview": "",
        }])
        newer = bus.set_pending_room(
            "a", chat_name="群", trigger_at=160.5, pending_count=3, interval_sec=120, preview="话" * 81,
        )
        snapshot = q.get_nowait()["pending_rooms"]
        self.assertEqual(snapshot, [{
            "chat_key": "a", "chat_name": "群", "direct": False, "remaining_sec": 60.5,
            "trigger_at": 160.5, "pending_count": 3, "interval_sec": 120, "preview": "话" * 80,
        }])
        self.assertEqual(snapshot, bus.runtime_state()["pending_rooms"])
        bus.clear_pending_room("a", older)
        self.assertTrue(q.empty())
        bus.set_pending_room("b")
        self.assertEqual(len(q.get_nowait()["pending_rooms"]), 2)
        bus.clear_pending_room("a", newer)
        self.assertEqual([room["chat_key"] for room in q.get_nowait()["pending_rooms"]], ["b"])
        bus.clear_pending_room("b")
        self.assertEqual(q.get_nowait()["pending_rooms"], [])
        bus.clear_pending_room("b")
        self.assertTrue(q.empty())

    def test_batch_trace_is_a_snapshot(self) -> None:
        builder = TurnTraceBuilder(bot_id="bot", chat_key="g", direct=False)
        info = {"pending_count": 3, "interval_sec": 180}
        builder.record_batch(info)
        info["pending_count"] = 0
        trace = builder.finalize(outcome="skipped")
        self.assertEqual(trace.stages["batch"], {"pending_count": 3, "interval_sec": 180})
