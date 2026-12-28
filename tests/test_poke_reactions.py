"""Tests for custom poke reactions: parsers, senders, settings schema, counters, FIFO queue, and runtime."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from relic.domain.events import IncomingEvent
from relic.domain.settings import (
    default_poke_policy_dict,
    default_settings_dict,
    effective_poke_policy,
    normalize_settings,
    validate_settings,
)
from relic.platforms.onebot.parser import onebot_event_to_incoming
from relic.platforms.onebot.sender import OneBotSender
from relic.platforms.webhook.driver import GenericWebhookDriver, WebhookSender, webhook_event_to_incoming
from relic.runtime.bot_engine import BotEngine
from relic.runtime.poke import (
    MAX_POKE_QUEUE,
    PokeCounterState,
    poke_scope_key,
    record_poke_hit,
    render_poke_preset,
    resolve_poke_step,
)
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app

ORIGIN = "http://127.0.0.1:18785"
MUT_HEADERS = {"Origin": ORIGIN, "X-Relic": "1"}


class TestPokeSchemaAndUnits(unittest.TestCase):
    def test_poke_policy_validation_normalization_and_group_override(self) -> None:
        st = default_settings_dict()
        self.assertIn("poke_policy", st)
        self.assertEqual(st["poke_policy"], default_poke_policy_dict())

        st["enabled_groups"] = ["888888", "999999"]
        st["poke_policy"] = {
            "enabled": True,
            "scope": "per_user",
            "reset_sec": 120,
            "overflow_mode": "loop",
            "steps": [
                {"preset_text": "别戳啦 {user}！", "call_model": False, "poke_back": True},
                {"preset_text": "第 {count} 次了", "call_model": True, "poke_back": True},
            ],
        }
        st["group_policies"]["888888"] = {
            "poke_policy": {
                "enabled": True,
                "scope": "per_room",
                "reset_sec": 0,
                "overflow_mode": "silent",
                "steps": [{"preset_text": "全群一起算第 {count} 次", "call_model": False, "poke_back": False}],
            }
        }
        validated = validate_settings(dict(st), set(), platform="onebot_v11")
        self.assertEqual(validated["poke_policy"]["scope"], "per_user")
        self.assertEqual(len(validated["poke_policy"]["steps"]), 2)
        self.assertEqual(validated["group_policies"]["888888"]["poke_policy"]["scope"], "per_room")

        eff_888 = effective_poke_policy(validated["poke_policy"], validated["group_policies"], "888888")
        eff_999 = effective_poke_policy(validated["poke_policy"], validated["group_policies"], "999999")
        self.assertEqual(eff_888["scope"], "per_room")
        self.assertEqual(eff_888["overflow_mode"], "silent")
        self.assertEqual(eff_999["scope"], "per_user")
        self.assertEqual(eff_999["overflow_mode"], "loop")

        # Invalid scope / negative reset / too many steps / control chars rejected
        for bad_poke in (
            {"enabled": True, "scope": "bad_scope"},
            {"enabled": True, "reset_sec": -1},
            {"enabled": True, "reset_sec": True},
            {"enabled": True, "overflow_mode": "explode"},
            {"enabled": True, "steps": [{"preset_text": "x" * 201}]},
            {"enabled": True, "steps": [{"preset_text": "hi\x07there"}]},
            {"enabled": True, "steps": [{}] * 21},
        ):
            bad = default_settings_dict()
            bad["poke_policy"] = bad_poke
            with self.assertRaises(ValueError):
                validate_settings(bad, set(), platform="onebot_v11")

        # Backward compatibility: legacy settings dict without poke_policy normalizes cleanly
        legacy = default_settings_dict()
        legacy.pop("poke_policy")
        norm = normalize_settings(legacy, platform="onebot_v11", strict=True)
        self.assertEqual(norm["poke_policy"], default_poke_policy_dict())

    def test_counter_reset_scopes_step_overflow_and_placeholder_rendering(self) -> None:
        counters: dict[str, PokeCounterState] = {}
        k_u1 = poke_scope_key("per_user", "111")
        k_u2 = poke_scope_key("per_user", "222")
        k_room = poke_scope_key("per_room", "111")
        self.assertNotEqual(k_u1, k_u2)
        self.assertNotEqual(k_u1, k_room)

        self.assertEqual(record_poke_hit(counters, k_u1, now=100.0, reset_sec=60), 1)
        self.assertEqual(record_poke_hit(counters, k_u1, now=130.0, reset_sec=60), 2)
        self.assertEqual(record_poke_hit(counters, k_u2, now=135.0, reset_sec=60), 1)
        # Inactivity >= 60s resets u1 back to 1
        self.assertEqual(record_poke_hit(counters, k_u1, now=190.0, reset_sec=60), 1)
        # reset_sec=0 never auto-resets
        self.assertEqual(record_poke_hit(counters, k_room, now=100.0, reset_sec=0), 1)
        self.assertEqual(record_poke_hit(counters, k_room, now=999999.0, reset_sec=0), 2)

        steps = [
            {"preset_text": "s1", "call_model": False, "poke_back": True},
            {"preset_text": "s2", "call_model": True, "poke_back": False},
        ]
        self.assertEqual(resolve_poke_step(steps, 1, "clamp")[0], 0)
        self.assertEqual(resolve_poke_step(steps, 2, "clamp")[0], 1)
        self.assertEqual(resolve_poke_step(steps, 5, "clamp")[0], 1)
        self.assertEqual(resolve_poke_step(steps, 3, "loop")[0], 0)
        self.assertEqual(resolve_poke_step(steps, 4, "loop")[0], 1)
        self.assertEqual(resolve_poke_step(steps, 3, "silent"), (-1, None))

        # Single-pass rendering prevents double substitution when speaker contains {count}
        rendered = render_poke_preset(
            "{user} 戳了 {bot} 第 {count} 次",
            count=3,
            speaker="恶作剧{count}",
            bot_name="小雨",
        )
        self.assertEqual(rendered, "恶作剧{count} 戳了 小雨 第 3 次")

    def test_onebot_and_webhook_poke_parsers(self) -> None:
        # Group poke targeting bot -> accepted
        ev1 = onebot_event_to_incoming(
            {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "self_id": 100001,
                "group_id": 888888,
                "user_id": 222222,
                "target_id": 100001,
                "time": 1700000000,
            },
            bound_self_id="100001",
            bot_name="小雨",
        )
        assert ev1 is not None
        self.assertEqual(ev1.event_type, "poke")
        self.assertEqual(ev1.chat_type, "group")
        self.assertEqual(ev1.chat_key, "888888")
        self.assertEqual(ev1.sender_id, "222222")
        self.assertEqual(ev1.target_id, "100001")

        # Two pokes in same second generate distinct message_ids
        ev2 = onebot_event_to_incoming(
            {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "self_id": 100001,
                "group_id": 888888,
                "user_id": 222222,
                "target_id": 100001,
                "time": 1700000000,
            },
            bound_self_id="100001",
        )
        assert ev2 is not None
        self.assertNotEqual(ev1.message_id, ev2.message_id)

        # Poke targeting someone else -> ignored
        self.assertIsNone(
            onebot_event_to_incoming(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 333333,
                },
                bound_self_id="100001",
            )
        )
        # Self-poke -> ignored (anti-loop!)
        self.assertIsNone(
            onebot_event_to_incoming(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 100001,
                    "target_id": 100001,
                },
                bound_self_id="100001",
            )
        )
        # Private poke -> accepted with private:<uid>
        priv = onebot_event_to_incoming(
            {
                "post_type": "notice",
                "notice_type": "notify",
                "sub_type": "poke",
                "self_id": 100001,
                "user_id": 222222,
                "target_id": 100001,
            },
            bound_self_id="100001",
        )
        assert priv is not None
        self.assertEqual(priv.chat_type, "private")
        self.assertEqual(priv.chat_key, "private:222222")

        # Generic webhook poke
        wh = webhook_event_to_incoming(
            {
                "event_type": "poke",
                "self_id": "bot_1",
                "chat_type": "group",
                "chat_id": "room_1",
                "sender_id": "u_9",
                "target_id": "bot_1",
                "message_id": "pk_1",
            },
            bound_self_id="bot_1",
        )
        assert wh is not None
        self.assertEqual(wh.event_type, "poke")
        self.assertEqual(wh.chat_key, "room_1")


class TestPokeRuntimeAndSenders(unittest.IsolatedAsyncioTestCase):
    async def test_onebot_sender_poke_back_and_fallback_and_webhook_sender(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            calls: list[tuple[str, dict]] = []

            async def _call_api(action: str, params: dict) -> dict:
                calls.append((action, params))
                if action == "send_poke":
                    raise RuntimeError("OneBot API send_poke failed (1404)")
                return {}

            sender = OneBotSender(SimpleNamespace(call_api=_call_api), td)
            await sender("group", "888888", {"action": "poke", "user_id": "222222"})
            self.assertEqual(
                calls,
                [
                    ("send_poke", {"group_id": 888888, "user_id": 222222}),
                    ("group_poke", {"group_id": 888888, "user_id": 222222}),
                ],
            )
            calls.clear()
            await sender("private", "222222", {"action": "poke", "user_id": "222222"})
            self.assertEqual(
                calls,
                [
                    ("send_poke", {"user_id": 222222}),
                    ("friend_poke", {"user_id": 222222}),
                ],
            )

            wh_sender = WebhookSender(bot_id="b1", stickers_dir=td, callback_url="", outbound_token="", allow_local_outbox=True)
            await wh_sender("group", "room_1", {"action": "poke", "user_id": "u_9"})
            self.assertEqual(wh_sender.outbox[-1]["action"], "poke")
            self.assertEqual(wh_sender.outbox[-1]["user_id"], "u_9")

    async def test_stacked_poke_queue_all_three_actions_per_user_and_per_room_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root)
            panel.apply_import_atomic(
                "seed.txt",
                "txt",
                [("戳一戳", "别戳我啦原话", "小雨", 1000)],
            )
            rev, st = panel.state()
            st["live_reply"] = True
            st["enabled_groups"] = ["888888", "999999"]
            st["reply_policy"]["bubble_delay_range"] = [0, 0]
            st["poke_policy"] = {
                "enabled": True,
                "scope": "per_user",
                "reset_sec": 60,
                "overflow_mode": "clamp",
                "steps": [
                    {"preset_text": "第{count}次别戳啦 {user}", "call_model": False, "poke_back": True},
                    {"preset_text": "再戳我叫模型了(第{count}次)", "call_model": True, "poke_back": True},
                ],
            }
            st["group_policies"]["999999"] = {
                "poke_policy": {
                    "enabled": True,
                    "scope": "per_room",
                    "reset_sec": 60,
                    "overflow_mode": "clamp",
                    "steps": [
                        {"preset_text": "全群第{count}次", "call_model": False, "poke_back": False},
                        {"preset_text": "全群爆发第{count}次", "call_model": False, "poke_back": True},
                    ],
                }
            }
            panel.save(rev, st)

            store = ChatStateRepo(root / "state.db")
            first_poke_entered = asyncio.Event()
            release_first_poke = asyncio.Event()
            delivered: list[tuple[str, str, str, str]] = []

            async def _fake_send(chat_type: str, chat_id: str, action: dict, line: str | None = None, index: int = 0) -> str:
                kind = action["action"]
                if kind == "poke" and chat_id == "888888" and not first_poke_entered.is_set():
                    first_poke_entered.set()
                    await release_first_poke.wait()
                delivered.append((chat_id, kind, str(action.get("user_id") or ""), line or ""))
                return f"mid_{len(delivered)}"

            class _FakeEngine:
                name = "小雨"
                model = "mock"
                vision = ""

                async def decide(self, *_args, **_kwargs):
                    return {"action": "reply", "bubbles": ["别戳我啦原话"], "source": "corpus", "via": "model"}

            bot = BotEngine(
                store,
                _FakeEngine(),
                _fake_send,
                owner=None,
                self_id="100001",
                name="小雨",
                bot_id="alice",
                platform="onebot_v11",
            )
            bot.panel = panel

            now = 1_700_000_000.0
            with patch("relic.runtime.bot_engine.time.time", return_value=now):
                # Non-whitelisted group: strictly ignored (zero counter, zero delivery)
                self.assertFalse(
                    bot.receive(
                        {
                            "post_type": "notice",
                            "notice_type": "notify",
                            "sub_type": "poke",
                            "self_id": 100001,
                            "group_id": 777777,
                            "user_id": 222222,
                            "target_id": 100001,
                        }
                    )
                )
                self.assertNotIn("777777", bot.rooms)

                # Group 888888 (per_user): stack 2 pokes from u1 while poke #1 is blocked in send()!
                self.assertTrue(
                    bot.receive(
                        {
                            "post_type": "notice",
                            "notice_type": "notify",
                            "sub_type": "poke",
                            "self_id": 100001,
                            "group_id": 888888,
                            "user_id": 222222,
                            "target_id": 100001,
                            "sender": {"nickname": "小明"},
                        }
                    )
                )
                await first_poke_entered.wait()

                # Second poke from same user stacks in FIFO queue while first is executing!
                self.assertTrue(
                    bot.receive(
                        {
                            "post_type": "notice",
                            "notice_type": "notify",
                            "sub_type": "poke",
                            "self_id": 100001,
                            "group_id": 888888,
                            "user_id": 222222,
                            "target_id": 100001,
                            "sender": {"nickname": "小明"},
                        }
                    )
                )
                # Another user in same group gets their OWN count=1 (per_user!)
                self.assertTrue(
                    bot.receive(
                        {
                            "post_type": "notice",
                            "notice_type": "notify",
                            "sub_type": "poke",
                            "self_id": 100001,
                            "group_id": 888888,
                            "user_id": 333333,
                            "target_id": 100001,
                            "sender": {"nickname": "小红"},
                        }
                    )
                )
                self.assertEqual(len(bot.rooms["888888"].poke_queue), 2)
                release_first_poke.set()
                await asyncio.gather(*list(bot.jobs))

            # Verify strict FIFO order and all 3 actions coexisting on poke #2 (poke_back + preset + model corpus reply!)
            self.assertEqual(
                delivered,
                [
                    ("888888", "poke", "222222", ""),
                    ("888888", "reply", "", "第1次别戳啦 小明"),
                    ("888888", "poke", "222222", ""),
                    ("888888", "reply", "", "再戳我叫模型了(第2次)"),
                    ("888888", "reply", "", "别戳我啦原话"),
                    ("888888", "poke", "333333", ""),
                    ("888888", "reply", "", "第1次别戳啦 小红"),
                ],
            )

            # Group 999999 (per_room override): two DIFFERENT users share one counter (1 -> 2)!
            delivered.clear()
            with patch("relic.runtime.bot_engine.time.time", return_value=now):
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 999999,
                        "user_id": 222222,
                        "target_id": 100001,
                    }
                )
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 999999,
                        "user_id": 333333,
                        "target_id": 100001,
                    }
                )
                await asyncio.gather(*list(bot.jobs))

            self.assertEqual(
                delivered,
                [
                    ("999999", "reply", "", "全群第1次"),
                    ("999999", "poke", "333333", ""),
                    ("999999", "reply", "", "全群爆发第2次"),
                ],
            )

            # After reset_sec (60s), counter resets back to 1!
            delivered.clear()
            with patch("relic.runtime.bot_engine.time.time", return_value=now + 65.0):
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 999999,
                        "user_id": 222222,
                        "target_id": 100001,
                    }
                )
                await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [("999999", "reply", "", "全群第1次")])
            store.close()

    async def test_safety_lock_bot_peer_and_queue_cap_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root)
            rev, st = panel.state()
            st["live_reply"] = False
            st["dry_run_in_observe"] = False
            st["enabled_groups"] = ["888888"]
            st["bot_peers"] = {"accounts": ["555555"], "hourly_limit": 0, "cooldown_sec": 300}
            st["poke_policy"] = {
                "enabled": True,
                "scope": "per_user",
                "reset_sec": 300,
                "overflow_mode": "clamp",
                "steps": [{"preset_text": "哼", "call_model": False, "poke_back": True}],
            }
            rev = panel.save(rev, st)

            store = ChatStateRepo(root / "state.db")
            sent: list[dict] = []

            async def _fake_send(_ct, _cid, action, line=None, _i=0):
                sent.append({**action, "line": line})
                return "m1"

            bot = BotEngine(store, SimpleNamespace(name="小雨", model="m", vision=""), _fake_send, owner=None, self_id="100001", name="小雨")
            bot.panel = panel

            # Observe silent: zero sends, zero counter increment
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(sent, [])
            self.assertEqual(bot.rooms["888888"].poke_counters, {})

            # Enable live_reply: bot_peer account must NOT be poked back or sent preset (hourly_limit=0)
            st["live_reply"] = True
            rev = panel.save(rev, st)
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 555555,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(sent, [])

            # Scripted preset_text is exempt from hourly rate limits & does NOT consume turns/bubbles!
            st["reply_policy"]["hourly_chat_turns"] = 1
            st["reply_policy"]["hourly_global_turns"] = 1
            st["reply_policy"]["hourly_chat_bubbles"] = 1
            st["reply_policy"]["hourly_direct_exempt"] = False
            st["poke_policy"]["steps"] = [{"preset_text": "限流测试", "call_model": False, "poke_back": False}]
            rev = panel.save(rev, st)
            for _ in range(3):
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 888888,
                        "user_id": 222222,
                        "target_id": 100001,
                    }
                )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(len(sent), 3)
            self.assertEqual([m["line"] for m in sent], ["限流测试"] * 3)
            usage_after_script = store.hourly_usage("888888")
            self.assertEqual(usage_after_script["chat_turns"], 0)
            self.assertEqual(usage_after_script["global_turns"], 0)
            self.assertEqual(usage_after_script["chat_bubbles"], 0)

            # Explicit queue capacity guard (MAX_POKE_QUEUE)
            st["reply_policy"]["hourly_chat_bubbles"] = 0
            st["reply_policy"]["hourly_chat_turns"] = 0
            st["reply_policy"]["hourly_global_turns"] = 0
            panel.save(rev, st)
            block_first = asyncio.Event()
            release_first = asyncio.Event()
            sent.clear()

            async def _blocking_send(_ct, _cid, action, line=None, _i=0):
                if not block_first.is_set():
                    block_first.set()
                    await release_first.wait()
                sent.append({**action, "line": line})
                return f"m_{len(sent)}"

            bot.send = _blocking_send
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await block_first.wait()
            for _ in range(MAX_POKE_QUEUE + 3):
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 888888,
                        "user_id": 222222,
                        "target_id": 100001,
                    }
                )
            self.assertEqual(len(bot.rooms["888888"].poke_queue), MAX_POKE_QUEUE)
            release_first.set()
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(len(sent), MAX_POKE_QUEUE + 1)
            store.close()

    async def test_poke_concurrency_safety_stop_room_disable_and_causal_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root)
            panel.apply_import_atomic("seed.txt", "txt", [("戳", "模型原话", "小雨", 1000)])
            rev, st = panel.state()
            st["live_reply"] = True
            st["enabled_groups"] = ["888888"]
            st["reply_policy"]["bubble_delay_range"] = [0, 0]
            st["poke_policy"] = {
                "enabled": True,
                "scope": "per_user",
                "reset_sec": 300,
                "overflow_mode": "clamp",
                "steps": [{"preset_text": "预定回复", "call_model": True, "poke_back": True}],
            }
            rev = panel.save(rev, st)
            store = ChatStateRepo(root / "state.db")

            # P2-1 + P1-4: poke_back failure does NOT stop preset_text & call_model,
            # and causal DB order is trigger -> preset -> model reply!
            delivered: list[tuple[str, str]] = []
            seen_prompt_rows: list[list[tuple[str, str, str]]] = []

            async def _send_fail_poke(_ct, _cid, action, line=None, _i=0):
                if action["action"] == "poke":
                    raise RuntimeError("poke failed")
                delivered.append((action["action"], line or ""))
                return f"mid_{len(delivered)}"

            class _InspectEngine:
                name = "小雨"
                model = "mock"
                vision = ""

                async def decide(self, *args, **kwargs):
                    rows = kwargs.get("rows") or (args[0] if args else [])
                    seen_prompt_rows.append(list(rows))
                    return {"action": "reply", "bubbles": ["模型原话"], "source": "corpus", "via": "model"}

            bot = BotEngine(store, _InspectEngine(), _send_fail_poke, owner=None, self_id="100001", name="小雨")
            bot.panel = panel
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                    "sender": {"nickname": "小明"},
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [("reply", "预定回复"), ("reply", "模型原话")])
            with store._lock:
                db_rows = store.db.execute(
                    "SELECT speaker, text FROM messages WHERE chat='888888' ORDER BY rowid ASC"
                ).fetchall()
            self.assertEqual(
                db_rows,
                [("小明", "[戳了戳小雨，第1次]"), ("机器人", "预定回复"), ("机器人", "模型原话")],
            )
            self.assertTrue(seen_prompt_rows)
            self.assertEqual([r[1] for r in seen_prompt_rows[-1][-2:]], ["小明", "机器人"])

            # P1-1: disabling poke_policy while model is in-flight blocks model send!
            delivered.clear()
            in_model = asyncio.Event()
            release_model = asyncio.Event()

            class _SlowModelEngine:
                name = "小雨"
                model = "mock"
                vision = ""

                async def decide(self, *_args, **_kwargs):
                    in_model.set()
                    await release_model.wait()
                    return {"action": "reply", "bubbles": ["模型原话"], "source": "corpus", "via": "model"}

            st["poke_policy"]["steps"] = [{"preset_text": "", "call_model": True, "poke_back": False}]
            rev = panel.save(rev, st)
            bot.engine = _SlowModelEngine()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await in_model.wait()
            st["poke_policy"]["enabled"] = False
            rev = panel.save(rev, st)
            release_model.set()
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [])

            # P1-2 Scenario B: same-tick receive(A) -> _stop_room -> receive(B) drains B cleanly!
            st["poke_policy"]["enabled"] = True
            st["poke_policy"]["steps"] = [{"preset_text": "新消息{count}", "call_model": False, "poke_back": False}]
            rev = panel.save(rev, st)
            delivered.clear()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            bot._stop_room("888888", bot.rooms["888888"])
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs), return_exceptions=True)
            self.assertEqual(len(delivered), 1)
            self.assertTrue(delivered[0][1].startswith("新消息"))

            # P0-2: enabling global safety lock during store.add blocks preset_text send!
            delivered.clear()
            orig_add = store.add
            in_add = asyncio.Event()
            release_add = asyncio.Event()

            def _slow_add(*args, **kwargs):
                in_add.set()
                # Synchronously toggle live_reply off before add returns
                nonlocal rev
                st["live_reply"] = False
                rev = panel.save(rev, st)
                return orig_add(*args, **kwargs)

            store.add = _slow_add  # type: ignore[method-assign]
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertTrue(in_add.is_set())
            self.assertEqual(delivered, [])
            store.add = orig_add  # type: ignore[method-assign]
            store.close()

    async def test_hourly_limits_apply_only_to_model_replies_not_scripted_poke_actions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            panel = CharacterPanel(root)
            panel.apply_import_atomic(
                "seed.txt",
                "txt",
                [(f"戳{i}", f"模型原话{i}", "小雨", 1000 + i) for i in range(1, 8)],
            )
            rev, st = panel.state()
            st["live_reply"] = True
            st["enabled_groups"] = ["888888"]
            st["reply_policy"]["bubble_delay_range"] = [0, 0]
            st["reply_policy"]["hourly_chat_turns"] = 1
            st["reply_policy"]["hourly_global_turns"] = 1
            st["reply_policy"]["hourly_chat_bubbles"] = 1
            st["reply_policy"]["hourly_direct_exempt"] = False
            st["bot_peers"] = {"accounts": ["555555"], "hourly_limit": 1, "cooldown_sec": 0}
            st["poke_policy"] = {
                "enabled": True,
                "scope": "per_user",
                "reset_sec": 300,
                "overflow_mode": "clamp",
                "steps": [
                    {"preset_text": "预定{count}", "call_model": False, "poke_back": True},
                ],
            }
            rev = panel.save(rev, st)
            store = ChatStateRepo(root / "state.db")
            delivered: list[tuple[str, str]] = []

            async def _fake_send(_ct, _cid, action, line=None, _i=0):
                delivered.append((action["action"], line or ""))
                return f"mid_{len(delivered)}"

            class _FakeEngine:
                name = "小雨"
                model = "mock"
                vision = ""
                seq = 0

                async def decide(self, *_args, **_kwargs):
                    self.seq += 1
                    return {"action": "reply", "bubbles": [f"模型原话{self.seq}"], "source": "corpus", "via": "model"}

            bot = BotEngine(store, _FakeEngine(), _fake_send, owner=None, self_id="100001", name="小雨")
            bot.panel = panel

            # 1. Scripted-only pokes (poke_back + preset_text) NEVER hit or increment hourly limits!
            for _ in range(3):
                bot.receive(
                    {
                        "post_type": "notice",
                        "notice_type": "notify",
                        "sub_type": "poke",
                        "self_id": 100001,
                        "group_id": 888888,
                        "user_id": 222222,
                        "target_id": 100001,
                    }
                )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(
                delivered,
                [
                    ("poke", ""),
                    ("reply", "预定1"),
                    ("poke", ""),
                    ("reply", "预定2"),
                    ("poke", ""),
                    ("reply", "预定3"),
                ],
            )
            usage = store.hourly_usage("888888")
            self.assertEqual(usage["chat_turns"], 0)
            self.assertEqual(usage["global_turns"], 0)
            self.assertEqual(usage["chat_proactive_turns"], 0)
            self.assertEqual(usage["chat_bubbles"], 0)

            # 2. Combo step (poke_back + preset_text + call_model): ONLY model reply consumes 1 turn & 1 bubble.
            st["reply_policy"]["hourly_chat_bubbles"] = 10
            st["poke_policy"]["steps"] = [{"preset_text": "组合{count}", "call_model": True, "poke_back": True}]
            rev = panel.save(rev, st)
            delivered.clear()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [("poke", ""), ("reply", "组合4"), ("reply", "模型原话1")])
            usage = store.hourly_usage("888888")
            self.assertEqual(usage["chat_turns"], 1)
            self.assertEqual(usage["global_turns"], 1)
            self.assertEqual(usage["chat_bubbles"], 1)

            # 3. Now hourly_chat_turns=1/1 is exhausted: scripted actions STILL run, while ONLY call_model is rate-limited!
            delivered.clear()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 222222,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [("poke", ""), ("reply", "组合5")])
            usage = store.hourly_usage("888888")
            self.assertEqual(usage["chat_turns"], 1)
            self.assertEqual(usage["global_turns"], 1)
            self.assertEqual(usage["chat_bubbles"], 1)

            # 4. bot_peer with hourly_limit=1: scripted preset does NOT eat bot_peer quota; ONLY call_model counts!
            st["reply_policy"]["hourly_chat_turns"] = 10
            st["reply_policy"]["hourly_global_turns"] = 10
            rev = panel.save(rev, st)
            delivered.clear()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 555555,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            # poke_back skipped for bot_peer; preset + call_model both sent; bot_peer_usage becomes 1
            self.assertEqual(delivered, [("reply", "组合1"), ("reply", "模型原话2")])
            self.assertEqual(store.bot_peer_usage("888888")[0], 1)
            self.assertEqual(store.hourly_usage("888888")["chat_turns"], 2)
            self.assertEqual(store.hourly_usage("888888")["chat_bubbles"], 2)

            # Second poke from bot_peer: call_model blocked by bot_peer_hourly_limit=1, scripted preset still exempt
            delivered.clear()
            bot.receive(
                {
                    "post_type": "notice",
                    "notice_type": "notify",
                    "sub_type": "poke",
                    "self_id": 100001,
                    "group_id": 888888,
                    "user_id": 555555,
                    "target_id": 100001,
                }
            )
            await asyncio.gather(*list(bot.jobs))
            self.assertEqual(delivered, [("reply", "组合2")])
            self.assertEqual(store.bot_peer_usage("888888")[0], 1)
            self.assertEqual(store.hourly_usage("888888")["chat_turns"], 2)
            store.close()

    def test_web_api_saves_and_loads_global_and_group_poke_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            app = create_app(reg, ORIGIN, auto_connect=False)
            with TestClient(app, base_url=ORIGIN) as client:
                c = client.post(
                    "/api/bots",
                    json={"bot_id": "poke_bot", "name": "小雨", "ws_url": "ws://127.0.0.1:18840"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(c.status_code, 200)
                st = client.get("/api/bots/poke_bot/state").json()
                self.assertEqual(st["state"]["poke_policy"], default_poke_policy_dict())

                st["state"]["enabled_groups"] = ["888888"]
                st["state"]["poke_policy"] = {
                    "enabled": True,
                    "scope": "per_user",
                    "reset_sec": 180,
                    "overflow_mode": "loop",
                    "steps": [{"preset_text": "戳第{count}次", "call_model": True, "poke_back": True}],
                }
                st["state"]["group_policies"]["888888"] = {
                    "poke_policy": {
                        "enabled": True,
                        "scope": "per_room",
                        "reset_sec": 60,
                        "overflow_mode": "clamp",
                        "steps": [{"preset_text": "群内{count}", "call_model": False, "poke_back": True}],
                    }
                }
                saved = client.post(
                    "/api/bots/poke_bot/save",
                    json={"rev": st["rev"], "state": st["state"]},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(saved.status_code, 200)
                reloaded = client.get("/api/bots/poke_bot/state").json()
                self.assertEqual(reloaded["state"]["poke_policy"]["scope"], "per_user")
                self.assertEqual(
                    reloaded["state"]["group_policies"]["888888"]["poke_policy"]["scope"], "per_room"
                )


if __name__ == "__main__":
    unittest.main()
