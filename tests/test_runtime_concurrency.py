"""Tests for arrival-order room state machine, backfill ordering, atomic send bookkeeping, and lifecycle locks."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from relic.domain.models import BOT_SPEAKER
from relic.platforms.onebot.webui import NapCatWebUIClient
from relic.providers.media import save_sticker_bytes
from relic.runtime import bot_engine as bot_mod
from relic.runtime.bot_engine import BotEngine
from relic.runtime.jobs import EnrichmentJob
from relic.runtime.manager import BotManager
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo
from tests.helpers import make_png_bytes


class TestRuntimeConcurrency(unittest.IsolatedAsyncioTestCase):
    def test_history_timeline_late_insert_quote_upgrade_and_rollback(self) -> None:
        store = ChatStateRepo(":memory:")
        self.addCleanup(store.close)
        store.add("before", "g", "甲", "同秒先到", ts=100)
        store.add("live", "g", "乙", "刚收到", ts=100)
        store.cache_external_message("quote", "g", "旧昵称", "引用缓存")
        store.cache_external_message("quote", "other", "其他群", "同一消息号")
        record = {"mid": "old", "ts": 90, "uid": "12345", "speaker": "甲", "text": "离线消息"}
        records = [
            record, {**record, "mid": "quote", "ts": 91, "files": [("image", "x")]},
            {**record, "mid": "live"}, {**record, "mid": "after", "ts": 100},
            {**record, "mid": "future", "ts": 101}, {**record, "mid": " "},
            {**record, "mid": "empty", "text": ""}, {**record, "mid": "zero", "ts": 0},
            {**record, "mid": "bad", "ts": "bad"},
        ]
        self.assertEqual(store.backfill_messages("g", iter(records)), 4)
        self.assertEqual(store.backfill_messages("g", records), 0)
        context = store.recent("g", through="live")
        self.assertEqual([r[0] for r in context], ["old", "quote", "before", "live"])
        self.assertFalse(store.answered("g", "live"))
        self.assertEqual(store.parent("g", "live"), ("live", "乙", "刚收到"))
        self.assertEqual(store.recent("other"), [])
        self.assertEqual(store.media_for("g", "quote", None, ""), ("quote", [("image", "x")]))
        self.assertIsNone(store.media_for("other", "quote", None, ""))
        rows = store.db.execute(
            "SELECT speaker,text,ts,uid,answered,proactive,is_backfilled,reaction_to FROM messages "
            "WHERE chat='g' AND mid IN ('old','quote') ORDER BY ts"
        ).fetchall()
        self.assertEqual(rows, [("甲", "离线消息", ts, "12345", 1, 0, 0, None) for ts in (90, 91)])

        with self.assertRaises(TypeError):
            store.backfill_messages("rollback", [records[1], {**record, "files": [object()]}])
        self.assertFalse(store.db.in_transaction)
        self.assertEqual(store.recent("rollback"), [])
        self.assertIsNone(store.db.execute("SELECT 1 FROM media WHERE chat='rollback'").fetchone())

    async def test_history_whitelist_revocation_failure_isolation_and_no_reply(self) -> None:
        panel = CharacterPanel(self.enterContext(tempfile.TemporaryDirectory()))
        panel.seen("99999", "未启用")
        rev, state = panel.state()
        state.update(
            enabled_groups=["11111", "22222", "33333", "44444"], live_reply=True,
            auto_collect={"enabled": True, "targets": ["55555"]},
        )
        rev = panel.save(rev, state)
        store = ChatStateRepo(":memory:")
        self.addCleanup(store.close)
        sender, engine = AsyncMock(), Mock()
        bot = BotEngine(store, engine, sender, owner="55555", self_id="12345", name="银手")
        bot.panel = panel
        bot.rooms["44444"].proactive_watermark_ts = 123
        store.record_proactive_watermark("44444", 123)
        ledger = store.db.execute("SELECT * FROM rate_events").fetchall()
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(chat, **kwargs):
            if chat == "11111":
                started.set()
                await release.wait()
            if chat == "33333":
                raise TimeoutError
            return [{
                "mid": "old", "uid": "55555", "speaker": "本人", "text": "银手 在吗",
                "ts": 100, "files": [("image", "x")],
            }]

        sender.fetch_group_history.side_effect = fetch
        with (
            patch.object(bot, "receive") as receive,
            patch.object(panel, "collect_live_utterance") as collect,
        ):
            task = asyncio.create_task(bot.backfill_enabled_groups(count=25, reason="test"))
            await started.wait()
            panel.save(rev, {**state, "enabled_groups": ["33333", "44444"]})
            release.set()
            self.assertEqual(await task, {"44444": 1})
            calls = sender.fetch_group_history.await_args_list
            self.assertEqual([c.args[0] for c in calls], ["11111", "33333", "44444"])
            sender.fetch_group_history.assert_awaited_with(
                "44444", count=25, self_id="12345", bot_name="银手", owner="55555",
            )
            self.assertEqual(await bot.backfill_enabled_groups(force=True), {})
            receive.assert_not_called()
            collect.assert_not_called()
        sender.assert_not_awaited()
        self.assertFalse(engine.mock_calls)
        self.assertFalse(bot.jobs | bot.bg_jobs)
        self.assertEqual(bot.rooms["44444"].proactive_watermark_ts, 123)
        self.assertEqual(store.db.execute("SELECT * FROM rate_events").fetchall(), ledger)
        messages = store.db.execute("SELECT chat, answered FROM messages").fetchall()
        self.assertEqual(messages, [("44444", 1)])
        self.assertEqual(store.db.execute("SELECT chat FROM media").fetchall(), [("44444",)])
        assert bot.obs
        events = bot.obs.list_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "platform")
        self.assertEqual(events[0]["detail"], {
            "action": "history_backfill", "reason": "test", "added": 1, "groups": {"44444": 1},
        })

    async def test_history_serialization_cooldown_cancellation_and_epoch(self) -> None:
        store = ChatStateRepo(":memory:")
        self.addCleanup(store.close)
        active = True
        sender = AsyncMock()
        bot = BotEngine(store, object(), sender, None, "12345", should_save=lambda: active)
        self.assertEqual(await bot.backfill_enabled_groups(), {})
        bot.panel = Mock()
        bot.panel.state.return_value = (1, {"enabled_groups": ["11111"]})
        bot.panel.snapshot.return_value = {"enabled": True}
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(chat, **kwargs):
            started.set()
            await release.wait()
            return []

        sender.fetch_group_history.side_effect = fetch
        with patch.object(bot_mod, "time") as clock:
            clock.monotonic.return_value = 100
            first = bot.schedule_history_backfill()
            assert first is not None
            await started.wait()
            second = bot.schedule_history_backfill()
            assert second is not None
            self.assertEqual(bot.bg_jobs, {first, second})
            clock.monotonic.return_value = 120
            release.set()
            self.assertEqual(await asyncio.gather(first, second), [{}, {}])
            sender.fetch_group_history.assert_awaited_once()
            clock.monotonic.return_value = 130
            self.assertEqual(await bot.backfill_enabled_groups(), {})
            self.assertEqual(sender.fetch_group_history.await_count, 2)

        sender.fetch_group_history.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await bot.backfill_enabled_groups(force=True)

        async def invalidate(chat, **kwargs):
            nonlocal active
            active = False
            return [{"mid": "old", "text": "旧实例", "ts": 100}]

        sender.fetch_group_history.side_effect = invalidate
        self.assertEqual(await bot.backfill_enabled_groups(force=True), {})
        self.assertFalse(store.recent("11111"))
        sender.fetch_group_history.reset_mock()
        self.assertEqual(await bot.backfill_enabled_groups(force=True), {})
        sender.fetch_group_history.assert_not_awaited()
        active = True
        bot.send = object()
        self.assertIsNone(bot.schedule_history_backfill())
        self.assertEqual(await bot.backfill_enabled_groups(), {})
        bot.send = sender
        bot.request_stop()
        self.assertIsNone(bot.schedule_history_backfill())
        self.assertEqual(await bot.backfill_enabled_groups(force=True), {})

    def test_full_history_and_dynamic_context_window(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = ChatStateRepo(Path(td) / "state.db")
            now = int(time.time())
            store.add("old1", "g1", "老群友", "三十天前的伏笔", ts=now - 30 * 86400, uid="101")
            for i in range(20):
                store.add(
                    f"m{i}",
                    "g1",
                    f"群友{i % 3}",
                    f"消息内容 {i}",
                    ts=now - (20 - i) * 20,
                    uid=str(200 + i % 3),
                )
            old_parent = store.parent("g1", "old1")
            assert old_parent is not None
            self.assertEqual(old_parent[2], "三十天前的伏笔")

            rows = store.recent("g1")
            self.assertEqual(len(rows), 14)
            self.assertEqual(rows[0][0], "m6")

            # Distant quoted anchor context pulls messages around the quoted mid even outside the recent window.
            around = store.context_around("g1", "m2", before=4, after=2, group=True)
            self.assertEqual([m for m, _, _ in around], ["old1", "m0", "m1", "m2", "m3", "m4"])

            for j in range(40):
                store.add(f"newer_{j}", "g1", "群友", f"新消息 {j}", ts=now + 100 + j, uid="301")
            store.add("delayed_target", "g1", "延迟群友", "延迟到达的提问", ts=now - 50, uid="302")
            rows_delayed = store.recent("g1", through="delayed_target")
            self.assertEqual(rows_delayed[-1][0], "delayed_target")

            store.add("same_mid", "g1", "群友A", "群A纯文字", ts=now + 200, uid="401")
            store.cache_external_message(
                "same_mid",
                "g2",
                "群友B",
                "[图片]",
                ts=now + 201,
                uid="402",
                files=[("image", "https://qpic.cn/b.png")],
            )
            self.assertIsNone(store.media_for("g1", "same_mid", None, "看图"))
            self.assertIsNotNone(store.media_for("g2", "same_mid", None, "看图"))

            store.add("live_a", "g2", "真人A", "刚刚的真实前文", ts=now + 202, uid="403")
            store.cache_external_message("bf_old", "g2", "历史人", "两分钟前的回溯消息", ts=now + 205, uid="404")
            store.add("live_b", "g2", "目标B", "接话", ts=now + 206, uid="405")
            prev = store.last_other_utterance("g2", "405", "live_b")
            assert prev is not None
            self.assertEqual(prev[0], "live_a")
            store.close()

    async def test_strict_whitelist_observe_auto_collect_and_instant_at(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            p.apply_import_atomic(
                "seed.jsonl",
                "onebot",
                [
                    ("在吗", "在啊怎么了", "1874", 1000),
                    ("在吗", "刚看见消息", "1874", 1005),
                    ("吃饭", "早就吃完了", "1874", 1010),
                    ("真的吗", "我怎么记得不是这样", "1874", 1015),
                    ("真的吗", "你别瞎说啊", "1874", 1020),
                ],
            )
            store = ChatStateRepo(Path(td) / "state.db")
            sent: list[tuple[str, str, str, str | None]] = []

            class FakeSend:
                stickers: dict[str, str] = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    sent.append((chat_type, chat_id, action["action"], line))
                    return f"sent_{len(sent)}"

                async def lookup_message(self, chat, mid, **kw):
                    if str(mid) == "remote_q1":
                        return {
                            "mid": "remote_q1",
                            "uid": "77777",
                            "speaker": "老王",
                            "text": "今晚谁请客吃夜宵",
                            "files": [],
                            "ts": int(time.time()) - 600,
                        }
                    if str(mid) == "remote_bot_old":
                        return {
                            "mid": "remote_bot_old",
                            "uid": "10001",
                            "speaker": BOT_SPEAKER,
                            "text": "我昨天说的那句话",
                            "files": [],
                            "ts": int(time.time()) - 3600,
                        }
                    return None

            seen_decide: list[tuple[bool, tuple[str, str] | None, int]] = []

            class FakeEngine:
                name = "银手"
                model = "mock-chat"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                def embedding_base_url(self):
                    return ""

                async def plan_retrieval(self, rows, direct, config, **kw):
                    return {
                        "queries": ["在啊怎么了", "刚看见消息", "我怎么记得不是这样", "你别瞎说啊"],
                        "mood": "自然",
                    }

                async def decide(self, rows, direct, **kw):
                    seen_decide.append((direct, kw.get("quoted_message"), len(rows)))
                    hits = kw.get("corpus_hits") or []
                    if len(hits) >= 2:
                        return {
                            "action": "reply",
                            "bubbles": [hits[0]["reply"], hits[1]["reply"]],
                            "source": "corpus",
                            "via": "model",
                        }
                    return {"action": "silent", "via": "model"}

            b = BotEngine(store, FakeEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
            b.panel = p

            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10001,
                    "group_id": 111111,
                    "group_name": "未开白名单群",
                    "user_id": 55555,
                    "message_id": "m_blocked",
                    "sender": {"nickname": "张三"},
                    "message": [
                        {"type": "at", "data": {"qq": "10001"}},
                        {"type": "text", "data": {"text": "在吗"}},
                    ],
                }
            )
            await asyncio.gather(*list(b.jobs | b.bg_jobs))
            self.assertIn("111111", p.list_rooms())
            self.assertEqual(len(sent), 0)
            self.assertIsNone(store.parent("111111", "m_blocked"))

            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = False
            st["proactive_interval"] = 0
            st["auto_collect"] = {"enabled": True, "targets": ["55555"]}
            rev = p.save(rev, st)

            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10001,
                    "group_id": 111111,
                    "group_name": "测试群",
                    "user_id": 55555,
                    "message_id": "m_obs_text",
                    "sender": {"nickname": "目标人物"},
                    "message": [{"type": "text", "data": {"text": "今天这代码写得我汗流浃背了"}}],
                }
            )
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10001,
                    "group_id": 111111,
                    "group_name": "测试群",
                    "user_id": 55555,
                    "message_id": "m_obs_img",
                    "sender": {"nickname": "目标人物"},
                    "message": [
                        {"type": "text", "data": {"text": "看这张图"}},
                        {"type": "image", "data": {"url": "https://qpic.cn/test.png"}},
                    ],
                }
            )
            await asyncio.gather(*list(b.jobs | b.bg_jobs))
            self.assertEqual(len(sent), 0)
            self.assertEqual(len(seen_decide), 0)
            self.assertEqual(p.list_batches()["total_pairs"], 6)

            st["live_reply"] = True
            rev = p.save(rev, st)

            with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "group_name": "测试群",
                        "user_id": 66666,
                        "message_id": "m_direct_q",
                        "sender": {"nickname": "李四"},
                        "message": [
                            {"type": "reply", "data": {"id": "remote_q1"}},
                            {"type": "at", "data": {"qq": "10001"}},
                            {"type": "text", "data": {"text": "你怎么看"}},
                        ],
                    }
                )
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "group_name": "测试群",
                        "user_id": 77778,
                        "message_id": "m_chatter",
                        "sender": {"nickname": "插话王"},
                        "message": [{"type": "text", "data": {"text": "路过水一句"}}],
                    }
                )
                await asyncio.gather(*list(b.jobs | b.bg_jobs))

            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0][2], "quote_reply")
            self.assertEqual(seen_decide[0][0], True)
            self.assertEqual(seen_decide[0][1], ("老王", "今晚谁请客吃夜宵"))

            sent.clear()
            seen_decide.clear()
            with p.db() as db:
                db.execute("DELETE FROM corpus_usage")
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "group_name": "测试群",
                        "user_id": 66666,
                        "message_id": "m_quote_bot_old",
                        "sender": {"nickname": "李四"},
                        "message": [
                            {"type": "reply", "data": {"id": "remote_bot_old"}},
                            {"type": "text", "data": {"text": "你昨天真是这么说的？"}},
                        ],
                    }
                )
                await asyncio.sleep(0.05)
                await asyncio.gather(*list(b.jobs | b.bg_jobs))

            self.assertEqual(len(sent), 2)
            self.assertEqual(seen_decide[0][1], (BOT_SPEAKER, "我昨天说的那句话"))
            store.close()

    async def test_proactive_mid_send_bookkeeping_is_truly_atomic_under_cancel(self) -> None:
        """Real race test: calling cancel_proactive() while bubble 1 is in flight inside self.send()
        MUST allow bubble 1's history & cooldown bookkeeping to complete, while cancelling bubble 2!"""
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            p.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [("嗨", "第一句主动原话", "u1", 1000), ("嗨", "第二句主动原话", "u1", 1005)],
            )
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = True
            st["quiet_hours"] = [0, 0]
            st["proactive_interval"] = 30
            p.save(rev, st)

            store = ChatStateRepo(Path(td) / "state.db")
            in_send_event = asyncio.Event()
            release_send = asyncio.Event()
            sent_lines: list[str] = []

            class BlockingSend:
                stickers: dict[str, str] = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    if index == 0:
                        in_send_event.set()
                        await release_send.wait()
                    sent_lines.append(line or "")
                    return f"pro_mid_{index}"

            class FakeEngine:
                name = "银手"
                model = "mock"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": ["第一句主动原话", "第二句主动原话"], "mood": "自然"}

                async def decide(self, *a, **kw):
                    return {
                        "action": "reply",
                        "bubbles": ["第一句主动原话", "第二句主动原话"],
                        "source": "corpus",
                        "via": "model",
                    }

            b = BotEngine(store, FakeEngine(), BlockingSend(), owner="90001", self_id="10001", name="银手")
            b.panel = p

            with patch.object(b, "_wait_proactive", return_value=None), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 601,
                        "message_id": "m_pro_1",
                        "message": [{"type": "text", "data": {"text": "大家今天聊啥呢"}}],
                    }
                )
                await asyncio.wait_for(in_send_event.wait(), timeout=2.0)
                # While bubble 0 is mid-network-send, user sends a STOP command!
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 601,
                        "message_id": "m_stop_now",
                        "message": [
                            {"type": "at", "data": {"qq": "10001"}},
                            {"type": "text", "data": {"text": "别说了"}},
                        ],
                    }
                )
                release_send.set()
                await asyncio.gather(*list(b.jobs | b.bg_jobs))

            # Bubble 0 was sent AND recorded in history & 3h cooldown; Bubble 1 was aborted!
            self.assertEqual(sent_lines, ["第一句主动原话"])
            self.assertIsNotNone(store.parent("111111", "pro_mid_0"))
            self.assertTrue(p.reply_cooling("第一句主动原话"))
            self.assertFalse(p.reply_cooling("第二句主动原话"))
            store.close()

    async def test_dual_concurrent_unknown_quotes_stop_order_and_sticker_hot_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            asset_id, fname = save_sticker_bytes(Path(td), make_png_bytes())
            p.add_asset(asset_id, fname, "u1", 1000, fname)
            p.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [("A", "回复A1", "u1", 1000), ("A", "回复A2", "u1", 1005), ("B", "回复B1", "u1", 1010), ("B", "回复B2", "u1", 1015)],
            )
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = True
            st["stickers_enabled"] = True
            st["stickers"] = [{"id": asset_id, "text": "笑死", "on": True}]
            p.save(rev, st)

            # Hot-toggle stickers OFF mid-inference -> sticker blocked!
            store_stk = ChatStateRepo(Path(td) / "stk.db")
            stk_sent: list[str] = []

            class StkSend:
                stickers: dict[str, str] = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    stk_sent.append(action["action"])
                    return "s1"

            class SlowStickerEngine:
                name = "银手"
                model = "mock"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": [], "mood": ""}

                async def decide(self, *a, **kw):
                    cur_rev, cur_st = p.state()
                    cur_st["stickers_enabled"] = False
                    p.save(cur_rev, cur_st)
                    return {"action": "sticker", "id": asset_id, "via": "model"}

            b_stk = BotEngine(store_stk, SlowStickerEngine(), StkSend(), owner="90001", self_id="10001", name="银手")
            b_stk.panel = p
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                b_stk.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 66666,
                        "message_id": "m_stk",
                        "message": [
                            {"type": "at", "data": {"qq": "10001"}},
                            {"type": "text", "data": {"text": "发表情包"}},
                        ],
                    }
                )
                await asyncio.gather(*list(b_stk.jobs | b_stk.bg_jobs))
            self.assertEqual(stk_sent, [])
            store_stk.close()

            # Dual concurrent unknown quotes & stop command order
            async def _run_case(a_text: str, b_text: str, release_order: str) -> list[str]:
                store = ChatStateRepo(Path(td) / f"s_{release_order}_{len(a_text)}_{len(b_text)}.db")
                gate_a, gate_b = asyncio.Event(), asyncio.Event()
                sent: list[str] = []

                class FakeSend:
                    stickers: dict[str, str] = {}

                    async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                        sent.append(line or "")
                        return f"s{len(sent)}"

                    async def lookup_message(self, chat, mid, **kw):
                        if str(mid) == "q_a":
                            await gate_a.wait()
                        else:
                            await gate_b.wait()
                        return {"mid": str(mid), "uid": "10001", "speaker": BOT_SPEAKER, "text": "旧话", "files": [], "ts": 1000}

                class FakeEngine:
                    name = "银手"
                    model = "mock"
                    vision = ""

                    def embedding_provider(self):
                        return None, ""

                    async def plan_retrieval(self, *a, **kw):
                        return {"queries": ["回复A1", "回复B1"], "mood": "自然"}

                    async def decide(self, rows, direct, **kw):
                        await asyncio.sleep(0.03)
                        if rows[-1][0] == "m_b":
                            return {"action": "reply", "bubbles": ["回复B1", "回复B2"], "source": "corpus", "via": "model"}
                        return {"action": "reply", "bubbles": ["回复A1", "回复A2"], "source": "corpus", "via": "model"}

                b = BotEngine(store, FakeEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
                b.panel = p
                with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                    b.receive({"post_type": "message", "message_type": "group", "self_id": 10001, "group_id": 111111, "user_id": 601, "message_id": "m_a", "message": [{"type": "reply", "data": {"id": "q_a"}}, {"type": "text", "data": {"text": a_text}}]})
                    b.receive({"post_type": "message", "message_type": "group", "self_id": 10001, "group_id": 111111, "user_id": 602, "message_id": "m_b", "message": [{"type": "reply", "data": {"id": "q_b"}}, {"type": "text", "data": {"text": b_text}}]})
                    if release_order == "a_first":
                        gate_a.set()
                        await asyncio.sleep(0.01)
                        gate_b.set()
                    else:
                        gate_b.set()
                        await asyncio.sleep(0.01)
                        gate_a.set()
                    await asyncio.sleep(0.06)
                    await asyncio.gather(*list(b.jobs | b.bg_jobs))
                store.close()
                with p.db() as db:
                    db.execute("DELETE FROM corpus_usage")
                return sent

            # When m_a resolves first and m_b arrives right after, BOTH direct replies are delivered in order!
            self.assertEqual(await _run_case("问A", "问B", "a_first"), ["回复A1", "回复A2", "回复B1", "回复B2"])
            # Stale backfill (m_a arriving before m_b but resolving AFTER m_b) still does not preempt m_b!
            self.assertEqual(await _run_case("问A", "问B", "b_first"), ["回复B1", "回复B2"])
            # Stop command ("别回了") still halts pending/in-flight direct turns immediately!
            self.assertEqual(await _run_case("问A", "别回了", "a_first"), [])
            self.assertEqual(await _run_case("别回了", "问B", "b_first"), ["回复B1", "回复B2"])

    async def test_bot_manager_concurrent_start_stop_and_epoch_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("b1", "角色1", "ws://127.0.0.1:19991")
            mgr = BotManager(reg, NapCatWebUIClient(), auto_connect=True)
            live_bridges: list[object] = []

            class FakeBridge:
                def __init__(self, *a, **kw):
                    self.connected = False
                    self.stopped = asyncio.Event()
                    live_bridges.append(self)

                async def run(self):
                    await self.stopped.wait()

                def stop(self):
                    self.stopped.set()

            with patch("relic.platforms.onebot.driver.OneBotBridge", FakeBridge):
                await asyncio.gather(mgr.start_bot("b1"), mgr.start_bot("b1"))
                self.assertEqual(len(mgr.runtimes), 1)
                self.assertEqual(sum(1 for br in live_bridges if not br.stopped.is_set()), 1)
                await mgr.stop_bot("b1")
                self.assertEqual(len(mgr.runtimes), 0)

            job = EnrichmentJob()
            job.start(
                reg.panel("b1"),
                {"api_key": "k", "base_url": "https://x.test/v1", "chat_model": "m", "embedding_model": ""},
                {"do_cards": True, "do_vectors": False},
            )
            job.cancel()
            assert job.task is not None
            await asyncio.gather(job.task, return_exceptions=True)
            self.assertFalse(job.running)
            await mgr.stop_all()

    async def test_pause_bot_mid_multi_bubble_stops_second_bubble_and_records_first(self) -> None:
        """P0-1 regression: pausing a character via BotManager.stop_bot while bubble 1 of a multi-bubble
        reply is in flight MUST record bubble 1 atomically and MUST NOT send bubble 2!"""
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "multi_stop",
                "多气泡暂停角色",
                platform="generic_webhook",
                self_id="bot_ms",
                platform_config={"inbound_secret": "s1", "allow_local_outbox": True},
            )
            p = reg.panel("multi_stop")
            p.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("你好", "第一条原话气泡", "u1", 1000),
                    ("你好", "第二条不应发出的原话", "u1", 1005),
                ],
            )
            rev, st = p.state()
            st["enabled_groups"] = ["room:test"]
            st["live_reply"] = True
            p.save(rev, st)

            mgr = BotManager(reg, auto_connect=True)
            await mgr.start_background()
            try:
                rt = mgr.runtimes["multi_stop"]

                in_bubble_0 = asyncio.Event()
                release_bubble_0 = asyncio.Event()
                sent_texts: list[str] = []

                class ControlledSender:
                    stickers: dict[str, str] = {}

                    async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                        if index == 0:
                            in_bubble_0.set()
                            await release_bubble_0.wait()
                        sent_texts.append(line or "")
                        return f"wh_mid_{index}"

                    async def get_group_list(self):
                        return []

                class TwoBubbleEngine:
                    name = "多气泡暂停角色"
                    model = "mock"
                    vision = ""

                    def embedding_snapshot(self):
                        return None, "", ""

                    async def close(self):
                        return None

                    async def plan_retrieval(self, *a, **kw):
                        return {"queries": ["第一条原话气泡", "第二条不应发出的原话"], "mood": "好"}

                    async def decide(self, *a, **kw):
                        return {
                            "action": "reply",
                            "bubbles": ["第一条原话气泡", "第二条不应发出的原话"],
                            "source": "corpus",
                            "via": "model",
                        }

                rt.bot.send = ControlledSender()
                rt.bot.engine = TwoBubbleEngine()
                rt.eng = rt.bot.engine  # type: ignore[assignment]

                with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                    await mgr.ingest_webhook_event(
                        "multi_stop",
                        {
                            "self_id": "bot_ms",
                            "chat_type": "group",
                            "chat_id": "room:test",
                            "message_id": "trig_1",
                            "sender_id": "usr_1",
                            "text": "你好",
                            "mentioned_bot": True,
                        },
                    )
                    await asyncio.wait_for(in_bubble_0.wait(), timeout=2.0)

                    # Trigger stop_bot concurrently while bubble 0 is mid-flight, then release bubble 0!
                    stop_task = asyncio.create_task(mgr.stop_bot("multi_stop"))
                    await asyncio.sleep(0.02)
                    release_bubble_0.set()
                    await asyncio.wait_for(stop_task, timeout=3.0)

                self.assertEqual(sent_texts, ["第一条原话气泡"])
                self.assertTrue(p.reply_cooling("第一条原话气泡"))
                self.assertFalse(p.reply_cooling("第二条不应发出的原话"))

                # Verify state.db recorded answered=1 and bubble 0 atomically, and metrics still queryable while paused!
                obs = mgr.get_observability_repo("multi_stop")
                metrics = obs.get_metrics_summary()
                self.assertEqual(metrics["last_24h"]["sent"], 1)
                traces = obs.list_traces(include_stages=True)
                self.assertEqual(len(traces), 1)
                self.assertEqual(traces[0]["final_bubbles"], ["第一条原话气泡"])
                self.assertEqual(
                    traces[0]["planned_bubbles"],
                    ["第一条原话气泡", "第二条不应发出的原话"],
                )
                self.assertTrue(traces[0]["stages"]["delivery"]["partial_delivery"])
                delivered = obs.list_events(kind="sent")
                self.assertEqual([ev["trace_id"] for ev in delivered], [traces[0]["trace_id"]])
                self.assertTrue(delivered[0]["detail"]["partial"])
                self.assertEqual(delivered[0]["detail"]["bubbles"], sent_texts)
            finally:
                await mgr.stop_all()
