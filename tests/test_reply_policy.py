"""Tests for reply policy: bubble range, hourly rate limits, mention reply probability, and dynamic suppression."""

from __future__ import annotations

import asyncio
import random
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from relic.domain.events import IncomingEvent
from relic.domain.pipeline import DraftDecision, RetrievalPlan, TurnContext
from relic.domain.settings import (
    compute_mention_suppression,
    default_settings_dict,
    effective_reply_policy,
    normalize_settings,
    validate_settings,
)
from relic.pipeline.decision import (
    build_corpus_catalog,
    build_sticker_catalog,
    filter_and_draw_candidate,
    local_fallback_select,
    parse_and_verify_candidates,
)
from relic.runtime.bot_engine import BotEngine, _bubble_pause_seconds
from relic.runtime.manager import BotManager
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import MUT_HEADERS, ORIGIN


class _FakeEngine:
    def __init__(self, bubble_batches: list[list[str]] | None = None) -> None:
        self.name = "测试角色"
        self.model = "fake-model"
        self.vision = ""
        self._batches = bubble_batches or [["原话一", "原话二", "原话三"]]
        self.calls = 0

    async def plan_retrieval(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"queries": ["原话"], "mood": "轻松"}

    async def decide(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        idx = min(self.calls, len(self._batches) - 1)
        self.calls += 1
        return {"action": "reply", "bubbles": list(self._batches[idx]), "source": "corpus", "via": "model"}


class _RecordingSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None, int]] = []
        self._seq = 0

    async def __call__(
        self, chat_type: str, chat_id: str, action: dict[str, Any], line: str | None, idx: int
    ) -> str:
        self._seq += 1
        self.sent.append((chat_type, chat_id, line, idx))
        return f"bot_mid_{self._seq}"


class TestReplyPolicy(unittest.TestCase):
    def test_text_cooldown_defaults_group_overrides_and_persistence(self) -> None:
        st = default_settings_dict()
        expected = {"text_cooldown_sec": 604800, "text_avoid_recent_count": 30}
        for key, default in expected.items():
            self.assertEqual(st["reply_policy"].pop(key), default)
        for result in (normalize_settings(st, strict=True), validate_settings(st, set())):
            for key, default in expected.items():
                self.assertEqual(result["reply_policy"][key], default)

        st["reply_policy"].update(text_cooldown_sec=600, text_avoid_recent_count=8)
        st["group_policies"] = {
            "123456": {"text_cooldown_sec": 0, "text_avoid_recent_count": None},
            "234567": {"text_cooldown_sec": None, "text_avoid_recent_count": 0},
            "345678": {"text_cooldown_sec": 2592000, "text_avoid_recent_count": 1000},
        }
        with tempfile.TemporaryDirectory() as td:
            panel = CharacterPanel(Path(td) / "panel")
            rev, _ = panel.state()
            panel.save(rev, st)
            _, stored = panel.state()
            self.assertEqual(stored["group_policies"]["123456"], {"text_cooldown_sec": 0})
            self.assertEqual(stored["group_policies"]["234567"], {"text_avoid_recent_count": 0})
            for chat, values in (
                ("123456", (0, 8)), ("234567", (600, 0)), ("345678", (2592000, 1000)),
                ("456789", (600, 8)), ("private:123456", (600, 8)),
            ):
                with self.subTest(chat=chat):
                    policy = panel.snapshot_typed(chat).reply_policy
                    self.assertEqual((policy["text_cooldown_sec"], policy["text_avoid_recent_count"]), values)

    def test_text_cooldown_rejects_invalid_integers(self) -> None:
        for key, limit in (("text_cooldown_sec", 2592000), ("text_avoid_recent_count", 1000)):
            for invalid in (-1, limit + 1, True, 0.0, "120", None):
                for group in (False, True):
                    if group and invalid is None:
                        continue
                    with self.subTest(key=key, invalid=invalid, group=group):
                        st = default_settings_dict()
                        if group:
                            st["group_policies"] = {"123456": {key: invalid}}
                        else:
                            st["reply_policy"][key] = invalid
                        with self.assertRaises(ValueError):
                            validate_settings(st, set())
                        with self.assertRaises(ValueError):
                            normalize_settings(st, strict=True)
                        self.assertEqual(normalize_settings(st), default_settings_dict())

    def test_bubble_delay_validation_and_normalization(self) -> None:
        st = default_settings_dict()
        self.assertEqual(st["reply_policy"].pop("bubble_delay_range"), [10.0, 20.0])
        self.assertEqual(normalize_settings(st)["reply_policy"]["bubble_delay_range"], [10.0, 20.0])
        st["reply_policy"]["bubble_delay_range"] = (10.126, 28.214)
        st["group_policies"] = {
            "123456": {"bubble_delay_range": [0, 30]},
            "234567": {"bubble_delay_range": None},
        }
        for result in (validate_settings(st, set()), normalize_settings(st, strict=True)):
            self.assertEqual(result["reply_policy"]["bubble_delay_range"], [10.13, 28.21])
            self.assertEqual(result["group_policies"], {"123456": {"bubble_delay_range": [0.0, 30.0]}})

        for invalid in (
            [], [1], [1, 2, 3], "12", [True, 2], [0, False], ["1", 2], [1, None],
            [-0.001, 1], [2, 1], [0, 60.001], [float("nan"), 2], [1, float("inf")],
        ):
            with self.subTest(invalid=invalid):
                bad = default_settings_dict()
                bad["reply_policy"]["bubble_delay_range"] = invalid
                with self.assertRaises(ValueError):
                    validate_settings(bad, set())
                self.assertEqual(normalize_settings(bad)["reply_policy"]["bubble_delay_range"], [10.0, 20.0])
                bad["reply_policy"]["bubble_delay_range"] = [0, 0]
                bad["group_policies"] = {"123456": {"bubble_delay_range": invalid}}
                with self.assertRaises(ValueError):
                    validate_settings(bad, set())
                self.assertEqual(normalize_settings(bad)["group_policies"], {})

    def test_bubble_delay_overrides_and_inheritance_copy_ranges(self) -> None:
        base = {"bubble_delay_range": [0.5, 2.5]}
        groups = {"123456": {"bubble_delay_range": [0, 0]}, "234567": {"bubble_delay_range": None}}
        for chat, expected in (("123456", [0, 0]), ("234567", [0.5, 2.5]), ("345678", [0.5, 2.5])):
            policy, _ = effective_reply_policy(base, groups, chat, 180)
            self.assertEqual(policy["bubble_delay_range"], expected)
            policy["bubble_delay_range"][0] = 10
        self.assertEqual(groups["123456"]["bubble_delay_range"], [0, 0])
        self.assertEqual(base["bubble_delay_range"], [0.5, 2.5])

    def test_bubble_pause_seeded_range_and_length_bias(self) -> None:
        def samples(item: dict[str, str]) -> list[float]:
            rng = random.Random(42)
            return [_bubble_pause_seconds(item, delay_range=[0.25, 4.5], rng=rng) for _ in range(50)]

        short = {"type": "text", "text": "嗯"}
        brief = samples(short)
        long = samples({"type": "text", "text": "话" * 60})
        stickers = samples({"type": "sticker", "id": "s1"})
        self.assertEqual(brief, samples(short))
        for values in (brief, long, stickers):
            self.assertTrue(all(0.25 <= value <= 4.5 for value in values))
            self.assertGreater(len(set(values)), 1)
        self.assertGreater(sum(long), sum(brief))
        self.assertGreater(sum(long), sum(stickers))

    def test_bubble_pause_defaults_clamping_and_disabled_guard(self) -> None:
        item = {"type": "text", "text": "好"}
        rng = random.Random(11)
        self.assertTrue(10.0 <= _bubble_pause_seconds(item, rng=rng) <= 20.0)
        state = rng.getstate()
        for bounds, expected in (([0, 0], 0.0), ([-3, -1], 0.0), ([61, 65], 60.0), ([2.3456] * 2, 2.346)):
            self.assertEqual(_bubble_pause_seconds(item, delay_range=bounds, rng=rng), expected)
        for interval in (0.0, -1.0):
            with patch("relic.runtime.bot_engine.BUBBLE_INTERVAL", interval):
                self.assertEqual(_bubble_pause_seconds(item, delay_range=[2, 5], rng=rng), 0.0)
        self.assertEqual(rng.getstate(), state)

    def test_settings_validation_and_group_override_resolution(self) -> None:
        st = default_settings_dict()
        st["enabled_groups"] = ["123456"]
        st["reply_policy"] = {
            "bubble_range": [1, 3],
            "direct_reply_prob": 0.75,
            "hourly_chat_turns": 10,
            "hourly_proactive_turns": 4,
            "hourly_global_turns": 40,
            "hourly_chat_bubbles": 25,
            "hourly_direct_exempt": True,
            "mention_suppress_enabled": True,
            "mention_suppress_window_min": 45,
            "mention_suppress_threshold": 2,
            "mention_suppress_strength": 0.8,
        }
        st["group_policies"] = {
            "123456": {
                "proactive_interval": 300,
                "bubble_range": [2, 4],
                "direct_reply_prob": 0.5,
                "hourly_chat_turns": 6,
            }
        }
        out = validate_settings(st, set())
        self.assertEqual(out["reply_policy"]["bubble_range"], [1, 3])
        self.assertEqual(out["reply_policy"]["direct_reply_prob"], 0.75)
        eff_pol, eff_iv = effective_reply_policy(
            out["reply_policy"], out["group_policies"], "123456", out["proactive_interval"]
        )
        self.assertEqual(eff_iv, 300)
        self.assertEqual(eff_pol["bubble_range"], [2, 4])
        self.assertEqual(eff_pol["direct_reply_prob"], 0.5)
        self.assertEqual(eff_pol["hourly_chat_turns"], 6)
        self.assertEqual(eff_pol["hourly_global_turns"], 40)

        # Invalid bubble range (min > max)
        bad = default_settings_dict()
        bad["reply_policy"]["bubble_range"] = [5, 2]
        with self.assertRaises(ValueError):
            validate_settings(bad, set())

        # Invalid direct_reply_prob
        bad2 = default_settings_dict()
        bad2["reply_policy"]["direct_reply_prob"] = 1.5
        with self.assertRaises(ValueError):
            validate_settings(bad2, set())

    def test_bubble_range_enforced_in_selector_and_local_fallback(self) -> None:
        corpus = build_corpus_catalog([f"原话{i}" for i in range(1, 6)])
        stickers = build_sticker_catalog({})

        # Verifier caps text bubbles at max_bubbles
        ver_capped = parse_and_verify_candidates(
            "回复1：\n1: 原话1\n2: 原话2\n3: 原话3\n4: 原话4",
            corpus,
            stickers,
            max_bubbles=3,
        )
        self.assertEqual(ver_capped.candidates[0].text_bubbles(), ["原话1", "原话2", "原话3"])

        # Single bubble accepted on direct=True, rejected on proactive when min_bubbles=2
        ver_single = parse_and_verify_candidates("回复1：\n1: 原话1", corpus, stickers, max_bubbles=3)
        draw_direct = filter_and_draw_candidate(ver_single.candidates, min_bubbles=2, direct=True)
        self.assertIsNotNone(draw_direct.chosen)
        assert draw_direct.chosen is not None
        self.assertEqual(draw_direct.chosen.text_bubbles(), ["原话1"])

        ver_single2 = parse_and_verify_candidates("回复1：\n1: 原话1", corpus, stickers, max_bubbles=3)
        draw_pro = filter_and_draw_candidate(ver_single2.candidates, min_bubbles=2, direct=False)
        self.assertIsNone(draw_pro.chosen)

        # Local fallback respects min_bubbles & max_bubbles
        hits = [{"reply": f"原话{i}", "speaker": "A", "score": 1.0 - i * 0.1} for i in range(1, 6)]
        local_act = local_fallback_select(
            [("m1", "群友", "聊聊")],
            True,
            {"reply"},
            {"labels": {}},
            corpus_hits=hits,
            min_bubbles=3,
            max_bubbles=4,
            rng=random.Random(1),
        )
        self.assertEqual(local_act["action"], "reply")
        self.assertEqual(len(local_act["bubbles"]), 3)

    def test_mention_aliases_are_literal_and_ignore_urls(self) -> None:
        async def scenario():
            with tempfile.TemporaryDirectory() as td:
                reg = RegistryRepo(Path(td))
                url = "ws://127.0.0.1:18786"
                for invalid in ("demo", [" "], [1], ["a"] * 33):
                    with self.assertRaises(ValueError):
                        reg.register("bot", "角色", url, platform_config={"mention_aliases": invalid})
                reg.register("bot", "角色", url, platform_config={"mention_aliases": ["小猫", "Demo"]})
                reg.register("bot", "角色", url)
                aliases = reg.get("bot")["platform_config_dict"]["mention_aliases"]
                store = ChatStateRepo(Path(td) / "state.db")
                bot = BotEngine(store, _FakeEngine([]), _RecordingSender(), None, "10001", aliases=tuple(aliases))
                try:
                    with patch.object(bot, "_schedule_direct") as direct:
                        for i, text in enumerate(("小猫在吗", "DEMO!", "https://example.com/demo")):
                            bot.receive(IncomingEvent(
                                platform="onebot_v11", self_id="10001", chat_type="group", chat_id="88888",
                                chat_key="88888", message_id=str(i + 1), sender_id="77777", sender_name="群友",
                                text=text,
                            ))
                        self.assertEqual(direct.call_count, 2)
                finally:
                    store.close()
        asyncio.run(scenario())

    def test_mention_suppression_formula(self) -> None:
        pol = {
            "mention_suppress_enabled": True,
            "mention_suppress_window_min": 60,
            "mention_suppress_threshold": 3,
            "mention_suppress_strength": 0.5,
        }
        below = compute_mention_suppression(2, 180, pol)
        self.assertFalse(below["active"])
        self.assertEqual(below["effective_interval"], 180)
        self.assertEqual(below["proactive_pass_prob"], 1.0)

        at_th = compute_mention_suppression(3, 180, pol)
        self.assertTrue(at_th["active"])
        self.assertEqual(at_th["multiplier"], 1.5)
        self.assertEqual(at_th["effective_interval"], 270)
        self.assertAlmostEqual(at_th["proactive_pass_prob"], round(1.0 / 1.5, 4))

        high = compute_mention_suppression(5, 180, pol)
        self.assertEqual(high["multiplier"], 2.5)
        self.assertEqual(high["effective_interval"], 450)

    def test_global_safety_during_hourly_check_blocks_notice_and_unsent_bubbles(self) -> None:
        async def scenario(stop_at: str) -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                panel = CharacterPanel(root / "panel")
                panel.apply_import_atomic("seed", "txt", [("问", "原话一", "A", 1), ("问", "原话二", "A", 2)])
                rev, st = panel.state()
                st.update(live_reply=True, enabled_groups=["88888"], dry_run_in_observe=True)
                st["reply_policy"].update(bubble_range=[2, 2], bubble_delay_range=[0, 0], rate_limit_notice="歇会儿")
                st["group_policies"] = {"88888": {"direct_reply_prob": 1.0}}
                rev = panel.save(rev, st)
                store = ChatStateRepo(root / "state.db")
                sender = _RecordingSender()
                bot = BotEngine(store, _FakeEngine([["原话一", "原话二"]]), sender, owner="99999", self_id="10001", name="测试角色", bot_id="b1")
                bot.panel = panel
                original = bot._check_hourly_limits

                def check(chat: str, **kwargs: Any) -> tuple[bool, str, dict[str, Any]]:
                    # Pre-inference checks omit continuing. Each outbound bubble supplies it explicitly.
                    phase = "notice" if "continuing" not in kwargs else "second" if kwargs["continuing"] else "first"
                    if phase == stop_at:
                        st["live_reply"] = False
                        panel.save(rev, st)
                        if phase == "notice":
                            return False, "hourly_chat_turns", {"chat_turns": 1, "limit": 1}
                    return original(chat, **kwargs)

                try:
                    with patch.object(bot, "_check_hourly_limits", check), patch("relic.runtime.bot_engine.DIRECT_DELAY", 0):
                        bot.receive(IncomingEvent(
                            platform="onebot_v11", self_id="10001", chat_type="group", chat_id="88888",
                            chat_key="88888", message_id="at", sender_id="77777", sender_name="群友",
                            text="测试角色 在吗", mentioned_bot=True,
                        ))
                        await asyncio.gather(*bot.jobs)
                    self.assertFalse(panel.state()[1]["live_reply"])
                    self.assertEqual([item[2] for item in sender.sent], ["原话一"] if stop_at == "second" else [])
                finally:
                    store.close()

        for phase in ("notice", "first", "second"):
            with self.subTest(phase=phase):
                asyncio.run(scenario(phase))

    def test_direct_reply_prob_and_hourly_limits_in_bot_engine(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                panel = CharacterPanel(root / "panel")
                panel.apply_import_atomic(
                    "seed",
                    "txt",
                    [(f"问{i}", f"原话{i}", "A", i) for i in range(1, 12)],
                )
                rev, st = panel.state()
                st["live_reply"] = True
                st["enabled_groups"] = ["88888"]
                st["quiet_hours"] = [0, 0]
                st["reply_policy"]["direct_reply_prob"] = 0.0
                st["reply_policy"]["bubble_range"] = [1, 2]
                st["group_policies"] = {"88888": {"bubble_delay_range": [0.5, 1.5]}}
                panel.save(rev, st)

                store = ChatStateRepo(root / "state.db")
                eng = _FakeEngine(
                    bubble_batches=[
                        ["原话1", "原话2", "原话3"],
                        ["原话4", "原话5", "原话6"],
                        ["原话7", "原话8", "原话9"],
                    ]
                )
                sender = _RecordingSender()
                bot = BotEngine(
                    store,
                    eng,
                    sender,
                    owner="99999",
                    self_id="10001",
                    name="测试角色",
                    bot_id="b1",
                    rng=random.Random(42),
                )
                bot.panel = panel

                with (
                    patch("relic.runtime.bot_engine.DIRECT_DELAY", 0.0),
                    patch("relic.runtime.bot_engine.BUBBLE_INTERVAL", 0.0),
                    patch(
                        "relic.runtime.bot_engine._bubble_pause_seconds", wraps=_bubble_pause_seconds
                    ) as pause,
                ):
                    # 1. Group @ skipped when direct_reply_prob=0.0
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="88888",
                            chat_key="88888",
                            message_id="m_at_1",
                            sender_id="77777",
                            sender_name="群友",
                            text="测试角色 你好",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*bot.jobs)
                    self.assertEqual(len(sender.sent), 0)
                    # Mention was still recorded in rate_events!
                    self.assertEqual(store.recent_mentions("88888", 3600), 1)

                    # 2. Private owner DM is NOT blocked by direct_reply_prob=0.0
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="private",
                            chat_id="99999",
                            chat_key="private:99999",
                            message_id="m_priv_1",
                            sender_id="99999",
                            sender_name="主人",
                            text="私聊测试",
                        )
                    )
                    await asyncio.gather(*bot.jobs)
                    # Bubble range max=2 clamped the 3 bubbles from fake engine to 2
                    self.assertEqual(len(sender.sent), 2)
                    pause.assert_called_once_with(
                        {"type": "text", "text": "原话2"}, delay_range=[10.0, 20.0], rng=bot.rng
                    )
                    pause.reset_mock()

                    # 3. Enable direct_reply_prob=1.0 and set hourly_chat_turns=1
                    rev, st = panel.state()
                    st["reply_policy"]["direct_reply_prob"] = 1.0
                    st["reply_policy"]["hourly_chat_turns"] = 1
                    st["reply_policy"]["hourly_direct_exempt"] = False
                    panel.save(rev, st)

                    sender.sent.clear()
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="88888",
                            chat_key="88888",
                            message_id="m_at_2",
                            sender_id="77777",
                            sender_name="群友",
                            text="测试角色 第一次",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*bot.jobs)
                    self.assertEqual(len(sender.sent), 2)
                    pause.assert_called_once_with(
                        {"type": "text", "text": "原话5"}, delay_range=[0.5, 1.5], rng=bot.rng
                    )
                    await asyncio.gather(*bot.bg_jobs)
                    assert bot.obs is not None
                    delays = {
                        t["trigger_mid"]: t["stages"]["policy"]["bubble_delay_range"]
                        for t in bot.obs.list_traces(include_stages=True)
                    }
                    self.assertEqual(delays["m_priv_1"], [10.0, 20.0])
                    self.assertEqual(delays["m_at_2"], [0.5, 1.5])

                    # Second @ in same hour is rate-limited!
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="88888",
                            chat_key="88888",
                            message_id="m_at_3",
                            sender_id="77777",
                            sender_name="群友",
                            text="测试角色 第二次",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*bot.jobs)
                    self.assertEqual(len(sender.sent), 2)

                    # 4. Exempt direct from hourly limit -> now passes!
                    rev, st = panel.state()
                    st["reply_policy"]["hourly_direct_exempt"] = True
                    panel.save(rev, st)
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="88888",
                            chat_key="88888",
                            message_id="m_at_4",
                            sender_id="77777",
                            sender_name="群友",
                            text="测试角色 豁免",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*bot.jobs)
                    self.assertEqual(len(sender.sent), 4)

                await asyncio.gather(*bot.bg_jobs)
                bot.obs.close()
                store.close()

        asyncio.run(_run())

    def test_dynamic_mention_suppression_reduces_proactive_replies(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                panel = CharacterPanel(root / "panel")
                panel.apply_import_atomic("seed", "txt", [("你好", "原话一", "A", 1)])
                rev, st = panel.state()
                st["live_reply"] = True
                st["enabled_groups"] = ["88888"]
                st["quiet_hours"] = [0, 0]
                st["proactive_interval"] = 60
                st["reply_policy"]["bubble_range"] = [1, 1]
                st["reply_policy"]["mention_suppress_enabled"] = True
                st["reply_policy"]["mention_suppress_threshold"] = 2
                st["reply_policy"]["mention_suppress_strength"] = 1.0  # at 2 mentions -> 2x interval = 120s
                panel.save(rev, st)

                store = ChatStateRepo(root / "state.db")
                store.record_rate_event("88888", "mention")
                store.record_rate_event("88888", "mention")

                eng = _FakeEngine(bubble_batches=[["原话一"]])
                sender = _RecordingSender()
                bot = BotEngine(
                    store,
                    eng,
                    sender,
                    owner=None,
                    self_id="10001",
                    name="测试角色",
                    bot_id="b1",
                    rng=random.Random(2),  # First roll exceeds the suppressed pass probability of 0.5.
                )
                bot.panel = panel

                with patch("relic.runtime.bot_engine.time", wraps=time) as clock:
                    clock.time.return_value = int(time.time())

                    async def advance(deadline: float) -> None:
                        clock.time.return_value = deadline

                    with patch.object(bot, "_wait_proactive", side_effect=advance) as wait:
                        for i, interval in enumerate((120, 60)):
                            if i:
                                rev, st = panel.state()
                                st["reply_policy"]["mention_suppress_enabled"] = False
                                panel.save(rev, st)
                            deadline = clock.time() + interval
                            bot.receive(
                                IncomingEvent(
                                    platform="onebot_v11",
                                    self_id="10001",
                                    chat_type="group",
                                    chat_id="88888",
                                    chat_key="88888",
                                    message_id=f"m_bg_{i}",
                                    sender_id="77777",
                                    sender_name="群友",
                                    text=("今天吃啥", "晚上吃火锅吗")[i],
                                )
                            )
                            await asyncio.gather(*bot.jobs, *bot.bg_jobs)
                            wait.assert_awaited_once_with(deadline)
                            wait.reset_mock()
                            self.assertEqual(len(sender.sent), i)

                store.close()

        asyncio.run(_run())

    def test_web_api_saves_policy_and_exposes_policy_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("pol_bot", "策略角色", "ws://127.0.0.1:18786")
            reg.set_active("pol_bot", False)
            app = create_app(reg, ORIGIN, auto_connect=False)
            with TestClient(app, base_url=ORIGIN) as client:
                r = client.get("/api/bots/pol_bot/state")
                self.assertEqual(r.status_code, 200)
                body = r.json()
                rev = body["rev"]
                st = body["state"]
                self.assertEqual(st["reply_policy"]["bubble_range"], [2, 5])
                self.assertEqual(st["reply_policy"]["bubble_delay_range"], [10.0, 20.0])

                st["enabled_groups"] = ["555555"]
                st["reply_policy"]["bubble_range"] = [1, 4]
                st["reply_policy"]["bubble_delay_range"] = [1.1, 2.7]
                st["reply_policy"]["direct_reply_prob"] = 0.65
                st["reply_policy"]["hourly_chat_turns"] = 12
                st["group_policies"] = {"555555": {"direct_reply_prob": 0.4, "hourly_chat_bubbles": 20}}
                st["group_policies"]["555555"]["bubble_delay_range"] = [0, 0]

                sr = client.post("/api/bots/pol_bot/save", json={"rev": rev, "state": st}, headers=MUT_HEADERS)
                self.assertEqual(sr.status_code, 200)
                saved = client.get("/api/bots/pol_bot/state").json()["state"]
                self.assertEqual(saved["reply_policy"]["bubble_delay_range"], [1.1, 2.7])
                preview = client.post(
                    "/api/bots/pol_bot/simulate",
                    json={"message": "你好", "use_model": False, "record_trace": False},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(preview.json()["trace"]["stages"]["policy"]["bubble_delay_range"], [1.1, 2.7])

                store = app.state.manager.get_observability_repo("pol_bot")._chat_repo
                for kind in ["mention"] * 4 + ["direct_turn", "proactive_turn", "bubble"]:
                    store.record_rate_event("555555", kind)
                mr = client.get("/api/bots/pol_bot/metrics")
                self.assertEqual(mr.status_code, 200)
                ps = mr.json()["policy_status"]
                self.assertEqual(ps["hourly_global_turns"], 60)
                self.assertIn("555555", ps["by_chat"])
                self.assertEqual(ps["global_turns"], 2)
                room = ps["by_chat"]["555555"]
                self.assertEqual(room["limits"]["bubble_delay_range"], [0.0, 0.0])
                self.assertEqual(room["chat_turns"], 2)
                self.assertEqual(room["chat_proactive_turns"], 1)
                self.assertEqual(room["chat_bubbles"], 1)
                self.assertEqual(room["recent_mentions"], 4)
                self.assertTrue(room["suppression"]["active"])
                self.assertEqual(room["suppression"]["multiplier"], 2)
                self.assertEqual(room["suppression"]["proactive_pass_prob"], 0.5)
                self.assertEqual(ps["by_chat"]["555555"]["limits"]["direct_reply_prob"], 0.4)
                self.assertEqual(ps["by_chat"]["555555"]["limits"]["hourly_chat_bubbles"], 20)

    def test_private_chat_settings_validation_and_normalization(self) -> None:
        st = default_settings_dict()
        self.assertEqual(st["private_chat"], {"enabled": False, "whitelist": []})

        st["private_chat"] = {"enabled": True, "whitelist": ["123456", "123456", "987654"]}
        validated = validate_settings(st, set(), platform="onebot_v11")
        self.assertEqual(validated["private_chat"], {"enabled": True, "whitelist": ["123456", "987654"]})

        # Invalid QQ number in private whitelist is rejected
        bad = default_settings_dict()
        bad["private_chat"] = {"enabled": True, "whitelist": ["0123"]}
        with self.assertRaises(ValueError):
            validate_settings(bad, set(), platform="onebot_v11")

        # Generic webhook allows alphanumeric user IDs
        wh = default_settings_dict()
        wh["private_chat"] = {"enabled": True, "whitelist": ["usr_alice", "usr_bob"]}
        wh_out = validate_settings(wh, set(), platform="generic_webhook")
        self.assertEqual(wh_out["private_chat"]["whitelist"], ["usr_alice", "usr_bob"])

        # Legacy settings without private_chat normalize cleanly
        norm = normalize_settings({"schema_version": 2, "live_reply": True}, strict=True)
        self.assertEqual(norm["private_chat"], {"enabled": False, "whitelist": []})

    def test_private_chat_authorization_no_rate_limit_and_no_proactive(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                panel = CharacterPanel(Path(td) / "panel")
                panel.apply_import_atomic(
                    "b",
                    "txt",
                    [
                        ("在吗", "在呢", "s", 1),
                        ("干嘛", "摸鱼中", "s", 2),
                        ("吃了吗", "刚吃饱", "s", 3),
                        ("睡了吗", "还没睡", "s", 4),
                    ],
                )
                rev, st = panel.state()
                st["live_reply"] = True
                st["proactive_interval"] = 0
                st["quiet_hours"] = [9, 10]
                st["reply_policy"]["bubble_range"] = [1, 2]
                st["reply_policy"]["direct_reply_prob"] = 0.0
                st["reply_policy"]["hourly_chat_turns"] = 1
                st["reply_policy"]["hourly_global_turns"] = 1
                st["reply_policy"]["hourly_chat_bubbles"] = 1
                st["reply_policy"]["hourly_direct_exempt"] = False
                rev = panel.save(rev, st)

                store = ChatStateRepo(Path(td) / "state.db")
                sent_events: list[asyncio.Event] = []
                sent_records: list[tuple[str, str, str]] = []

                async def fake_send(
                    chat_type: str,
                    chat_id: str,
                    action: dict,
                    line: str | None = None,
                    index: int = 0,
                ) -> str:
                    sent_records.append((chat_type, chat_id, line or ""))
                    if sent_events:
                        sent_events[-1].set()
                    return f"m_{len(sent_records)}"

                fake_engine = _FakeEngine([["在呢"], ["摸鱼中"], ["刚吃饱"], ["还没睡"]])
                bot = BotEngine(
                    store=store,
                    engine=fake_engine,
                    send=fake_send,
                    owner="99999",
                    self_id="10001",
                    name="测试角色",
                    bot_id="b_priv",
                    rng=random.Random(7),
                )
                bot.panel = panel

                with (
                    patch("relic.runtime.bot_engine.DIRECT_DELAY", 0.0),
                    patch("relic.runtime.bot_engine.BUBBLE_INTERVAL", 0.0),
                ):
                    # 1. Default private_chat.enabled=False: non-owner DM rejected with zero persistence
                    accepted = bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="private",
                            chat_id="20001",
                            chat_key="private:20001",
                            message_id="pm_1",
                            sender_id="20001",
                            sender_name="路人甲",
                            text="你好呀",
                        )
                    )
                    self.assertFalse(accepted)
                    self.assertEqual(store.recent("private:20001"), [])
                    self.assertEqual(len(sent_records), 0)

                    # 2. Enable private_chat with whitelist=["20001"]: 20001 allowed, 20002 rejected
                    st["private_chat"] = {"enabled": True, "whitelist": ["20001"]}
                    rev = panel.save(rev, st)

                    self.assertFalse(
                        bot.receive(
                            IncomingEvent(
                                platform="onebot_v11",
                                self_id="10001",
                                chat_type="private",
                                chat_id="20002",
                                chat_key="private:20002",
                                message_id="pm_2",
                                sender_id="20002",
                                sender_name="路人乙",
                                text="在吗",
                            )
                        )
                    )
                    self.assertEqual(store.recent("private:20002"), [])

                    ev1 = asyncio.Event()
                    sent_events.append(ev1)
                    self.assertTrue(
                        bot.receive(
                            IncomingEvent(
                                platform="onebot_v11",
                                self_id="10001",
                                chat_type="private",
                                chat_id="20001",
                                chat_key="private:20001",
                                message_id="pm_3",
                                sender_id="20001",
                                sender_name="路人甲",
                                text="在吗",
                            )
                        )
                    )
                    await asyncio.wait_for(ev1.wait(), timeout=2.0)
                    self.assertEqual(sent_records[-1], ("private", "20001", "在呢"))

                    # 3. Clear whitelist -> open to everyone, and multiple DMs bypass ALL rate limits
                    st["private_chat"] = {"enabled": True, "whitelist": []}
                    rev = panel.save(rev, st)

                    for i in range(3):
                        ev = asyncio.Event()
                        sent_events.append(ev)
                        self.assertTrue(
                            bot.receive(
                                IncomingEvent(
                                    platform="onebot_v11",
                                    self_id="10001",
                                    chat_type="private",
                                    chat_id="20002",
                                    chat_key="private:20002",
                                    message_id=f"pm_open_{i}",
                                    sender_id="20002",
                                    sender_name="路人乙",
                                    text=f"第 {i} 句私聊",
                                )
                            )
                        )
                        await asyncio.wait_for(ev.wait(), timeout=2.0)

                    # All 3 DMs replied (total 4 private replies) and rate_events remained completely empty!
                    self.assertEqual(len(sent_records), 4)
                    usage = store.hourly_usage("private:20002")
                    self.assertEqual(usage["chat_turns"], 0)
                    self.assertEqual(usage["global_turns"], 0)
                    self.assertEqual(usage["chat_bubbles"], 0)

                    # 4. Private chat NEVER schedules proactive turns
                    room = bot.rooms["private:20002"]
                    gen_before = room.generation
                    bot._schedule_proactive("private", "20002", "private:20002", room, "pm_open_2", None)
                    self.assertEqual(room.generation, gen_before)

                    # 5. Observe mode (live_reply=False) records DM but does NOT send
                    st["live_reply"] = False
                    rev = panel.save(rev, st)
                    self.assertTrue(
                        bot.receive(
                            IncomingEvent(
                                platform="onebot_v11",
                                self_id="10001",
                                chat_type="private",
                                chat_id="20002",
                                chat_key="private:20002",
                                message_id="pm_obs",
                                sender_id="20002",
                                sender_name="路人乙",
                                text="观察模式私聊",
                            )
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent_records), 4)

                store.close()

        asyncio.run(_run())

    def test_bot_peer_anti_loop_rate_limit_and_cooldown(self) -> None:
        # 1. Validation & normalization checks
        bad = default_settings_dict()
        bad["bot_peers"] = {"accounts": ["not_qq"], "hourly_limit": 2, "cooldown_sec": 60}
        with self.assertRaises(ValueError):
            validate_settings(bad, set(), platform="onebot_v11")
        bad2 = default_settings_dict()
        bad2["bot_peers"] = {"accounts": ["999888"], "hourly_limit": 99, "cooldown_sec": 60}
        with self.assertRaises(ValueError):
            validate_settings(bad2, set(), platform="onebot_v11")

        # 2. Runtime enforcement: hourly_limit, cooldown_sec, and hourly_limit=0 (never exempt by hourly_direct_exempt)
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as td:
                panel = CharacterPanel(Path(td), platform="onebot_v11")
                panel.apply_import_atomic(
                    "seed.jsonl",
                    "jsonl",
                    [("a", "在呢", "u1", 1000), ("b", "摸鱼中", "u1", 1005), ("c", "刚吃饱", "u1", 1010)],
                )
                rev, st = panel.state()
                st["live_reply"] = True
                st["enabled_groups"] = ["100001"]
                st["reply_policy"]["bubble_range"] = [1, 1]
                st["reply_policy"]["hourly_direct_exempt"] = True
                st["bot_peers"] = {"accounts": ["999888"], "hourly_limit": 1, "cooldown_sec": 0}
                rev = panel.save(rev, st)

                store = ChatStateRepo(Path(td) / "state.db")
                sent: list[str] = []

                async def fake_send(_ct, _cid, _act, line=None, index=0):
                    sent.append(line or "")
                    return f"s_{len(sent)}"

                eng = _FakeEngine([["在呢"], ["摸鱼中"], ["刚吃饱"]])
                bot = BotEngine(
                    store=store,
                    engine=eng,
                    send=fake_send,
                    owner="88888",
                    self_id="10001",
                    name="测试角色",
                    bot_id="b_peer",
                    rng=random.Random(3),
                )
                bot.panel = panel

                with (
                    patch("relic.runtime.bot_engine.DIRECT_DELAY", 0.0),
                    patch("relic.runtime.bot_engine.BUBBLE_INTERVAL", 0.0),
                ):
                    # First @ from bot peer 999888 succeeds (1/1)
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="bp_1",
                            sender_id="999888",
                            sender_name="别家机器人",
                            text="@测试角色 你好",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(store.bot_peer_usage("100001")[0], 1)

                    # Second @ from bot peer 999888 is blocked pre-LLM even with hourly_direct_exempt=True!
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="bp_2",
                            sender_id="999888",
                            sender_name="别家机器人",
                            text="@测试角色 再来一句",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 1)

                    # Cooldown check: raise hourly_limit=5, cooldown_sec=600 -> still blocked by cooldown!
                    st["bot_peers"] = {"accounts": ["999888"], "hourly_limit": 5, "cooldown_sec": 600}
                    rev = panel.save(rev, st)
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="bp_3",
                            sender_id="999888",
                            sender_name="别家机器人",
                            text="@测试角色 冷却测试",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 1)

                    # Normal human user 777666 is completely unaffected!
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="hu_1",
                            sender_id="777666",
                            sender_name="真人",
                            text="@测试角色 在吗",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 2)

                    # Custom rate_limit_notice: when hourly limit hits on @, replies with custom notice once per 60s!
                    st["reply_policy"]["hourly_chat_turns"] = 1
                    st["reply_policy"]["hourly_direct_exempt"] = False
                    st["reply_policy"]["rate_limit_notice"] = "本小时话太多了，歇会儿再聊～"
                    rev = panel.save(rev, st)
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="hu_rl_1",
                            sender_id="777666",
                            sender_name="真人",
                            text="@测试角色 再说一句",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 3)
                    self.assertEqual(sent[-1], "本小时话太多了，歇会儿再聊～")

                    # Anti-spam cooldown: immediate second @ within 60s does NOT spam the notice again!
                    bot.receive(
                        IncomingEvent(
                            platform="onebot_v11",
                            self_id="10001",
                            chat_type="group",
                            chat_id="100001",
                            chat_key="100001",
                            message_id="hu_rl_2",
                            sender_id="777666",
                            sender_name="真人",
                            text="@测试角色 怎么不理我",
                            mentioned_bot=True,
                        )
                    )
                    await asyncio.gather(*list(bot.jobs), return_exceptions=True)
                    self.assertEqual(len(sent), 3)

                store.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
