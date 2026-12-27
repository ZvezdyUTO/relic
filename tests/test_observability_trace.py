"""Tests for full observability: message receipt feed, 5-stage DecisionTrace, dry-run observe isolation, and metrics."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.observability.bus import BotLiveBus, ObservabilityHub
from relic.pipeline.decision import CharacterEngine
from relic.providers import openai_compat
from relic.runtime import bot_engine as bot_mod
from relic.runtime.bot_engine import BotEngine
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.observability_repo import ObservabilityRepo
from relic.storage.panel import CharacterPanel
from tests.helpers import fake_text_resp, fake_tool_resp


class TestObservabilityTrace(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "RELIC_ACP_COMMAND": "",
                "RELIC_RELAY_BASE_URL": "",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    async def test_whitelist_privacy_observe_dry_run_isolation_and_full_decision_trace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            panel = CharacterPanel(Path(td))
            panel.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("晚饭吃啥", "去吃烧烤吧", "u1", 1000),
                    ("晚饭吃啥", "顺便来两串烤茄子", "u1", 1005),
                    ("晚饭吃啥", "昨天导员找我签字了", "u1", 1010),
                ],
            )
            store = ChatStateRepo(Path(td) / "state.db")
            obs = ObservabilityRepo(store)
            bus = BotLiveBus("trace_bot")
            sub_q = bus.subscribe()

            sent: list[str] = []

            class FakeSend:
                stickers: dict[str, str] = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    sent.append(line or "")
                    return f"live_mid_{len(sent)}"

            fake_client = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=AsyncMock(
                            side_effect=[
                                # Dry-run turn: single full-corpus 3-candidate LLM call
                                fake_text_resp(
                                    "回复1：\n1: 去吃烧烤吧\n2: 顺便来两串烤茄子\n"
                                    "回复2：\n3: 昨天导员找我签字了"
                                ),
                                # Live turn: single full-corpus LLM call with 2-bubble reply
                                fake_text_resp(
                                    "回复1：\n1: 去吃烧烤吧\n2: 顺便来两串烤茄子"
                                ),
                            ]
                        )
                    )
                ),
                close=AsyncMock(),
            )

            with patch.object(openai_compat, "make_openai_client", return_value=fake_client):
                import random

                eng = CharacterEngine(
                    "银手",
                    lambda: {
                        "rev": 1,
                        "base_url": "https://api.test/v1",
                        "api_key": "k",
                        "chat_model": "mock-gpt",
                    },
                    rng=random.Random(1),
                )
                bot = BotEngine(
                    store,
                    eng,
                    FakeSend(),
                    owner="90001",
                    self_id="10001",
                    name="银手",
                    bot_id="trace_bot",
                    obs_repo=obs,
                    live_bus=bus,
                )
                bot.panel = panel

                # 1. Non-whitelisted group: ZERO event_logs and ZERO decision_traces!
                bot.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 222222,
                        "user_id": 501,
                        "message_id": "m_unauth",
                        "message": [{"type": "at", "data": {"qq": "10001"}}, {"type": "text", "data": {"text": "秘密群消息"}}],
                    }
                )
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))
                self.assertEqual(obs.list_events(), [])
                self.assertEqual(obs.list_traces(), [])

                # 2. Whitelisted group in Observe + dry_run_in_observe=True:
                # Runs full LLM Plan -> Recall -> Select -> Critic and writes trace (outcome="dry_run"),
                # but sends ZERO messages and does NOT mark cooldown or answered!
                rev, st = panel.state()
                st["enabled_groups"] = ["111111"]
                st["live_reply"] = False
                st["dry_run_in_observe"] = True
                rev = panel.save(rev, st)

                with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                    bot.receive(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 10001,
                            "group_id": 111111,
                            "group_name": "美食群",
                            "user_id": 502,
                            "message_id": "m_dry",
                            "sender": {"nickname": "吃货"},
                            "message": [
                                {"type": "at", "data": {"qq": "10001"}},
                                {"type": "text", "data": {"text": "晚饭吃啥"}},
                            ],
                        }
                    )
                    await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

                self.assertEqual(sent, [])
                self.assertFalse(store.answered("111111", "m_dry"))
                self.assertFalse(panel.reply_cooling("去吃烧烤吧"))

                traces = obs.list_traces()
                self.assertEqual(len(traces), 1)
                dry_trace = obs.get_trace(traces[0]["trace_id"])
                assert dry_trace is not None
                self.assertEqual(dry_trace["outcome"], "dry_run")
                self.assertEqual(dry_trace["mode"], "observe_dry_run")
                self.assertEqual(dry_trace["stages"]["catalog"]["unique_count"], 3)
                self.assertEqual(dry_trace["stages"]["select"]["tier"], "primary")
                self.assertEqual(len(dry_trace["stages"]["select"]["candidates"]), 2)
                self.assertEqual(dry_trace["stages"]["select"]["chosen_rank"], 1)
                self.assertEqual(len(dry_trace["final_bubbles"]), 2)

                # 3. Switch to Live mode -> sends bubbles AND records `sent` trace + telemetry metrics!
                st["live_reply"] = True
                rev = panel.save(rev, st)
                with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                    bot.receive(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 10001,
                            "group_id": 111111,
                            "group_name": "美食群",
                            "user_id": 503,
                            "message_id": "m_live",
                            "sender": {"nickname": "夜宵王"},
                            "message": [
                                {"type": "at", "data": {"qq": "10001"}},
                                {"type": "text", "data": {"text": "晚饭吃啥呀"}},
                            ],
                        }
                    )
                    await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

                self.assertEqual(len(sent), 2)
                self.assertNotIn("sending", {p["stage"] for p in dry_trace["stages"]["progress"]})
                live = next(t for t in obs.list_traces(include_stages=True) if t["outcome"] == "sent")
                history = live["stages"]["progress"]
                self.assertEqual([p["event"] for p in history].count("sent"), 2)
                self.assertIn("verifying", {p["stage"] for p in history})
                self.assertEqual(history[-1]["at_ms"], live["elapsed_ms"])
                metrics = obs.get_metrics_summary()
                self.assertEqual(metrics["last_24h"]["received"], 2)
                self.assertEqual(metrics["last_24h"]["dry_run"], 1)
                self.assertEqual(metrics["last_24h"]["sent"], 1)
                self.assertGreaterEqual(metrics["latency"]["samples"], 2)
                # Confirm only 2 total LLM calls (1 for dry-run, 1 for live) — no HyDE or Critic calls!
                self.assertEqual(fake_client.chat.completions.create.call_count, 2)
                # Confirm per-chat avoidance recorded for live sent bubbles
                self.assertTrue(panel.reply_cooling("去吃烧烤吧", chat="111111"))
                self.assertFalse(panel.reply_cooling("去吃烧烤吧", chat="999999"))

                # Live bus received real-time events
                self.assertFalse(sub_q.empty())
                bus.unsubscribe(sub_q)
                await eng.close()

                # Verify dry-run trace strictly separated planned_bubbles vs sent_bubbles
                self.assertEqual(len(dry_trace["planned_bubbles"]), 2)
                self.assertEqual(dry_trace["stages"]["delivery"]["sent_bubbles"], [])
                self.assertEqual(dry_trace["trigger_uid"], "502")
            obs.close()
            store.close()

    async def test_worker_thread_emit_sse_close_sentinel_pending_seq_and_owner_unmute_log(self) -> None:
        hub = ObservabilityHub()
        bus = hub.bus_for("b_obs")
        q = bus.subscribe()

        # 1. Pending room monotonic sequence token prevents stale clear from wiping newer pending entry
        seq1 = bus.set_pending_room("g1", chat_name="群1", direct=False, trigger_at=9999999999.0)
        seq2 = bus.set_pending_room("g1", chat_name="群1", direct=True, trigger_at=9999999999.0)
        bus.clear_pending_room("g1", seq1)
        self.assertEqual(len(bus.runtime_state()["pending_rooms"]), 1)
        bus.clear_pending_room("g1", seq2)
        self.assertEqual(len(bus.runtime_state()["pending_rooms"]), 0)

        for size in (1, 1, 0):
            pending = await asyncio.wait_for(q.get(), timeout=1.0)
            assert pending is not None
            self.assertEqual(pending["type"], "pending")
            self.assertEqual(len(pending["pending_rooms"]), size)

        # 2. Worker thread emit schedules safely onto the asyncio event loop
        await asyncio.to_thread(bus.emit, "event", {"summary": "来自工作线程的事件"})
        msg = await asyncio.wait_for(q.get(), timeout=1.0)
        assert msg is not None
        self.assertEqual(msg["summary"], "来自工作线程的事件")

        # 3. Removing bot from ObservabilityHub pushes None sentinel so SSE generators terminate immediately
        hub.remove("b_obs")
        end_sig = await asyncio.wait_for(q.get(), timeout=1.0)
        self.assertIsNone(end_sig)

        # 4. Owner "银手 说话" unmute command produces exactly ONE "received" log (no duplicate)
        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = True
            p.save(rev, st)
            store = ChatStateRepo(Path(td) / "state.db")
            obs = ObservabilityRepo(store)

            class SilentEngine:
                name = "银手"
                model = ""
                vision = ""

                def embedding_snapshot(self):
                    return None, "", ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": [], "mood": ""}

                async def decide(self, *a, **kw):
                    return {"action": "silent", "via": "local"}

            class DummySend:
                stickers: dict[str, str] = {}

                async def __call__(self, *a, **kw):
                    return "m1"

            bot = BotEngine(
                store,
                SilentEngine(),
                DummySend(),
                owner="90001",
                self_id="10001",
                name="银手",
                obs_repo=obs,
            )
            bot.panel = p
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                bot.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 90001,
                        "message_id": "m_speak",
                        "sender": {"nickname": "管理员"},
                        "message": [{"type": "text", "data": {"text": "银手 说话"}}],
                    }
                )
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

            received_logs = obs.list_events(kind="received")
            self.assertEqual(len(received_logs), 1)
            config_logs = obs.list_events(kind="config")
            self.assertEqual(len(config_logs), 1)
            obs.close()
            store.close()

    async def test_select_unavailable_failure_is_observable_in_event_and_trace(self) -> None:
        from relic.domain.pipeline import CriticReport, DraftDecision

        with tempfile.TemporaryDirectory() as td:
            p = CharacterPanel(Path(td))
            rev, st = p.state()
            st["enabled_groups"] = ["222222"]
            st["live_reply"] = True
            p.save(rev, st)
            p.apply_import_atomic(
                "chat.jsonl",
                "onebot",
                [
                    ("写诗", "不会写喵", "u1", 1000),
                    ("写诗", "你自己写吧", "u1", 1005),
                ],
            )
            store = ChatStateRepo(Path(td) / "state.db")
            obs = ObservabilityRepo(store)

            class FailingSelectEngine:
                name = "抗坏血酸"
                model = "deepseek-chat"
                vision = ""

                def embedding_snapshot(self):
                    return None, "", ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": ["不会写"], "mood": "调侃"}

                async def decide_with_report(self, *a, **kw):
                    draft = DraftDecision(
                        action="silent",
                        via="unavailable",
                        model="deepseek-chat",
                        elapsed_ms=420,
                        error="invalid_tool_call",
                        error_detail={
                            "reason": "no_tool_call",
                            "text_preview": "模型直接写了藏头诗",
                            "tool_choice": "required",
                        },
                    )
                    critic = CriticReport(enabled=True, verdict="skipped")
                    return {"action": "silent", "via": "unavailable"}, draft, critic

            class DummySend:
                stickers: dict[str, str] = {}

                async def __call__(self, *a, **kw):
                    return "m1"

            bot = BotEngine(
                store,
                FailingSelectEngine(),
                DummySend(),
                owner="90001",
                self_id="10001",
                name="抗坏血酸",
                obs_repo=obs,
            )
            bot.panel = p
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                bot.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 222222,
                        "user_id": 12345,
                        "message_id": "m_poem",
                        "sender": {"nickname": "C6H8O6"},
                        "message": [{"type": "text", "data": {"text": "抗坏血酸 写一个藏头诗"}}],
                    }
                )
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

            silent_logs = obs.list_events(kind="silent")
            self.assertEqual(len(silent_logs), 1)
            ev = silent_logs[0]
            self.assertTrue(ev["trace_id"])
            self.assertEqual(ev["detail"]["reason"], "select_unavailable")
            self.assertEqual(ev["detail"]["error"], "invalid_tool_call")
            self.assertEqual(ev["detail"]["error_detail"]["reason"], "no_tool_call")
            self.assertEqual(ev["detail"]["model"], "deepseek-chat")

            trace = obs.get_trace(ev["trace_id"])
            assert trace is not None
            self.assertEqual(trace["outcome"], "silent")
            self.assertEqual(trace["via"], "unavailable")
            self.assertEqual(trace["stages"]["select"]["error"], "invalid_tool_call")
            self.assertEqual(trace["stages"]["select"]["error_detail"]["reason"], "no_tool_call")
            self.assertEqual(trace["stages"]["delivery"]["reason"], "select_unavailable")
            self.assertEqual(trace["stages"]["delivery"]["error"], "invalid_tool_call")
            obs.close()
            store.close()

    async def test_mixed_text_and_sticker_burst_and_presend_backup_candidate_swap(self) -> None:
        from relic.providers.media import save_sticker_bytes
        from tests.helpers import make_png_bytes

        with tempfile.TemporaryDirectory() as td:
            panel = CharacterPanel(Path(td))
            asset_id, fname = save_sticker_bytes(Path(td), make_png_bytes())
            panel.add_asset(asset_id, fname, "u1", 1000, fname)
            panel.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("报错", "别着急，让监控再跑一会儿", "u1", 1000),
                    ("报错", "这个锅先放着，等它自己凉", "u1", 1005),
                ],
            )
            rev, st = panel.state()
            st["enabled_groups"] = ["333333"]
            st["live_reply"] = True
            st["group_policies"] = {"333333": {"text_cooldown_sec": 0}}
            st["stickers_enabled"] = True
            st["stickers"] = [{"id": asset_id, "text": "摊手的猫", "on": True}]
            panel.save(rev, st)

            store = ChatStateRepo(Path(td) / "state.db")
            obs = ObservabilityRepo(store)
            sent_ops: list[tuple[str, str | None]] = []

            class CaptureSend:
                stickers: dict[str, str] = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    sent_ops.append((action["action"], action.get("id") if action["action"] == "sticker" else line))
                    return f"mix_mid_{len(sent_ops)}"

            # Simulate a concurrent turn consuming candidate 1's text right before send -> _reserve_lock swaps to backup candidate 2 (mixed text + sticker)!
            class BackupSwapEngine:
                name = "派经"
                model = "mock"
                vision = ""

                async def decide_full_corpus(self, *a, **kw):
                    from relic.domain.pipeline import CriticReport, DraftDecision

                    panel.record_corpus_usage("333333", "别着急，让监控再跑一会儿")
                    # While the model was deciding, the group re-enabled time-only avoidance.
                    rev, current = panel.state()
                    current["group_policies"]["333333"] = {
                        "text_cooldown_sec": 600, "text_avoid_recent_count": 0,
                    }
                    panel.save(rev, current)
                    action = {
                        "action": "reply",
                        "bubbles": ["别着急，让监控再跑一会儿"],
                        "items": [{"type": "text", "text": "别着急，让监控再跑一会儿"}],
                        "via": "model",
                        "source": "corpus",
                        "meta": {
                            "backup_candidates": [
                                {
                                    "rank": 2,
                                    "weight": 3,
                                    "items": [
                                        {"type": "text", "text": "这个锅先放着，等它自己凉"},
                                        {"type": "sticker", "id": asset_id},
                                    ],
                                    "bubbles": ["这个锅先放着，等它自己凉"],
                                    "sticker_id": asset_id,
                                }
                            ]
                        },
                    }
                    draft = DraftDecision(
                        action="reply",
                        bubbles=["别着急，让监控再跑一会儿"],
                        items=action["items"],
                        via="model",
                        tier="primary",
                        model="mock",
                    )
                    return action, draft, CriticReport(enabled=False, verdict="skipped")

            bot = BotEngine(
                store,
                BackupSwapEngine(),
                CaptureSend(),
                owner="90001",
                self_id="10001",
                name="派经",
                obs_repo=obs,
            )
            bot.panel = panel
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                bot.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 333333,
                        "user_id": 777,
                        "message_id": "m_mix",
                        "sender": {"nickname": "测试群友"},
                        "message": [
                            {"type": "at", "data": {"qq": "10001"}},
                            {"type": "text", "data": {"text": "线上报错了"}},
                        ],
                    }
                )
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

            self.assertEqual(
                sent_ops,
                [
                    ("quote_reply", "这个锅先放着，等它自己凉"),
                    ("sticker", asset_id),
                ],
            )
            self.assertTrue(panel.reply_cooling("这个锅先放着，等它自己凉", chat="333333"))
            self.assertEqual(panel.snapshot("333333")["reply_policy"]["text_cooldown_sec"], 600)
            self.assertTrue(panel.sticker_cooling(asset_id, chat="333333"))
            obs.close()
            store.close()
