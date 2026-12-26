"""Tests for multi-platform abstraction: OneBot v11, Generic Webhook, and custom PlatformDriver registration."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from relic.domain.models import BOT_SPEAKER, OWNER_SPEAKER
from relic.platforms.onebot import (
    OneBotBridge,
    OneBotSender,
    parse_onebot_message,
    render_qr_data_uri,
    validate_media_url,
)
from relic.platforms.registry import PlatformRegistry, get_platform_driver
from relic.platforms.webhook import (
    GenericWebhookDriver,
    WebhookSender,
    verify_webhook_signature,
    webhook_event_to_incoming,
)
from relic.runtime import bot_engine as bot_mod
from relic.runtime.bot_engine import BotEngine
from relic.runtime.manager import BotManager
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo


class TestPlatformsMulti(unittest.IsolatedAsyncioTestCase):
    async def test_history_backfill_on_connect_and_verified_account_recovery(self) -> None:
        async def idle(_bridge):
            await asyncio.Event().wait()

        td = self.enterContext(tempfile.TemporaryDirectory())
        with patch.object(OneBotBridge, "run", idle):
            reg = RegistryRepo(Path(td))
            reg.register("qq", "QQ", self_id="12345", ws_url="ws://127.0.0.1:18786")
            mgr = BotManager(reg)
            self.addAsyncCleanup(mgr.stop_all)
            await mgr.start_bot("qq")
            rt = mgr.runtimes["qq"]
            bridge = rt.bridge
            assert isinstance(bridge, OneBotBridge) and bridge.on_connected and bridge.on_event
            rev, state = rt.panel.state()
            rt.panel.save(rev, {**state, "enabled_groups": ["11111"]})
            actions = []

            async def rpc(action, params=None, **kwargs):
                actions.append((action, params))
                if action == "get_group_list":
                    return [{"group_id": 22222, "group_name": "未授权"}]
                return [{"message_id": len(actions), "user_id": 78901, "message": "旧消息", "time": 50}]

            with patch.object(bridge, "call_api", rpc), patch.object(bot_mod, "time") as clock:
                clock.monotonic.return_value = 100
                await bridge.on_connected()
                self.assertEqual(rt.panel.list_rooms()["22222"], "未授权")
                self.assertEqual(len(rt.bot.bg_jobs), 1)
                await asyncio.gather(*rt.bot.bg_jobs)
                self.assertTrue(rt.store.answered("11111", "2"))
                await bridge.on_connected()
                await asyncio.gather(*rt.bot.bg_jobs)

                heartbeat = {
                    "post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 12345,
                }
                online = {**heartbeat, "status": {"online": True}}
                bridge.on_event(online)
                bridge.on_event({**heartbeat, "status": {"online": False}})
                bridge.on_event({**online, "self_id": 54321})
                bridge.on_event({**heartbeat, "status": {"online": 1}})
                self.assertFalse(rt.bot.bg_jobs)
                bridge.on_event(online)
                bridge.on_event(online)
                self.assertEqual(len(rt.bot.bg_jobs), 1)
                await asyncio.gather(*rt.bot.bg_jobs)
                self.assertTrue(rt.store.answered("11111", "4"))

            history = ("get_group_msg_history", {"group_id": 11111, "count": 30})
            self.assertEqual(actions, [("get_group_list", None), history] * 2)
            events = rt.obs.list_events(kind="platform")
            self.assertEqual([e["detail"]["reason"] for e in events], ["account_online", "connected"])

    async def test_onebot_history_boundaries_order_and_speakers(self) -> None:
        rpc = AsyncMock()
        sender = OneBotSender(SimpleNamespace(call_api=rpc), ".")
        for chat in ("", "private:11111", "group", "-1", " 11111"):
            self.assertEqual(await sender.fetch_group_history(chat), [])
        rpc.assert_not_awaited()

        base = {
            "message_id": 8, "message_type": "group", "group_id": 11111, "user_id": 12345,
            "time": 10, "message": "消息",
        }
        invalid = [
            {"group_id": 22222}, {"group_id": None},
            {"message_type": "private"}, {"message_type": None},
            {"self_id": 33333}, {"message_id": ""}, {"user_id": None}, {"time": 0}, {"time": -1},
            {"time": "invalid"}, {"time": True}, {"message": " "},
        ]
        rpc.return_value = {"messages": [
            None, *[{**base, **bad} for bad in invalid],
            {**base, "sender": {"nickname": BOT_SPEAKER + "分身"}},
            {**base, "message_id": "z", "message_seq": "2", "user_id": 90001},
            {**base, "message_id": "a", "message_seq": 2, "user_id": 10001},
            {**base, "message_id": 3, "sender": {"card": "12345678901234567", "nickname": "昵称"}},
            {"message_id": 9, "user_id": 55555, "time": "9",
             "raw_message": "[CQ:at,qq=10001][CQ:image,file=x]"},
        ]}
        records = await sender.fetch_group_history(
            "11111", count=99, self_id="10001", bot_name="银手", owner="90001",
        )
        rpc.assert_awaited_once_with(
            "get_group_msg_history", {"group_id": 11111, "count": 50}, timeout=8,
        )
        self.assertEqual([r["mid"] for r in records], ["9", "z", "a", "3", "8"])
        self.assertEqual([r["speaker"] for r in records], [
            "群友5555", OWNER_SPEAKER, BOT_SPEAKER, "1234567890123456", "群友2345",
        ])
        self.assertEqual(records[0], {
            "mid": "9", "uid": "55555", "speaker": "群友5555", "ts": 9,
            "text": "银手 [图片]", "files": [("image", "x")],
        })
        rpc.return_value = [base]
        self.assertEqual((await sender.fetch_group_history("11111", count=0))[0]["mid"], "8")
        rpc.assert_awaited_with("get_group_msg_history", {"group_id": 11111, "count": 1}, timeout=8)
        for response in (None, "invalid", {}, {"messages": {}}):
            rpc.return_value = response
            self.assertEqual(await sender.fetch_group_history("11111"), [])

    async def test_initial_presence_is_scoped_to_the_verified_socket(self) -> None:
        bridge = OneBotBridge("ws://127.0.0.1:9", http_url="http://127.0.0.1:9")
        ws = bridge._ws = object()
        bridge._conn_pending[ws] = {}
        with patch.object(bridge, "_call_on_ws", new_callable=AsyncMock) as rpc:
            rpc.return_value = {"online": True}
            self.assertIs(await bridge.initial_online(), True)
            rpc.assert_awaited_once_with(ws, {}, "get_status", timeout=3.0)
            rpc.return_value = {"online": False}
            self.assertIs(await bridge.initial_online(), False)
            rpc.return_value = {"online": "false"}
            self.assertIsNone(await bridge.initial_online())
            rpc.side_effect = TimeoutError()
            self.assertIsNone(await bridge.initial_online())

            async def replaced(*args, **kwargs):
                bridge._ws = object()
                return {"online": True}

            rpc.side_effect = replaced
            self.assertIsNone(await bridge.initial_online())

    async def test_qq_presence_uses_verified_status_then_account_heartbeat(self) -> None:
        async def idle(_bridge):
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as td, patch.object(OneBotBridge, "run", idle):
            reg = RegistryRepo(Path(td))
            reg.register("qq", "QQ", platform="onebot_v11", self_id="12345", ws_url="ws://127.0.0.1:18786")
            mgr = BotManager(reg)
            try:
                await mgr.start_bot("qq")
                bridge = mgr.runtimes["qq"].bridge
                assert isinstance(bridge, OneBotBridge) and bridge.on_event and bridge.verify_connection
                bridge._ws = SimpleNamespace(close=AsyncMock())
                self.assertEqual(mgr.runtime_summary("qq"), {"connected": True, "online": False})
                heartbeat = {"post_type": "meta_event", "meta_event_type": "heartbeat", "self_id": 12345}
                assert bridge.on_connected
                with patch.object(bridge, "initial_online", AsyncMock(return_value=True)), patch.object(
                    mgr.runtimes["qq"].sender, "get_group_list", AsyncMock(return_value=[])
                ):
                    await bridge.on_connected()
                    self.assertTrue(mgr.runtime_summary("qq")["online"])
                    self.assertTrue(await bridge.verify_connection(AsyncMock(return_value={"user_id": 12345})))

                    async def heartbeat_during_probe():
                        bridge.on_event({**heartbeat, "status": {"online": False}})
                        return True

                    bridge.initial_online.side_effect = heartbeat_during_probe
                    await bridge.on_connected()
                self.assertEqual(mgr.runtime_summary("qq"), {"connected": True, "online": False})
                bridge.on_event({**heartbeat, "self_id": 67890, "status": {"online": True}})
                bridge.on_event({**heartbeat, "status": {"online": "false"}})
                self.assertFalse(mgr.runtime_summary("qq")["online"])
                bridge.on_event({**heartbeat, "status": {"online": True}})
                self.assertTrue(mgr.runtime_summary("qq")["online"])
                self.assertTrue(await bridge.verify_connection(AsyncMock(return_value={"user_id": 12345})))
                self.assertEqual(mgr.runtime_summary("qq"), {"connected": True, "online": False})
                bridge.on_event({**heartbeat, "status": {"online": True}})
                self.assertTrue(mgr.runtime_summary("qq")["online"])
                bridge._ws = None
                self.assertFalse(mgr.runtime_summary("qq")["online"])
            finally:
                await mgr.stop_all()

    def test_onebot_parser_and_qr_svg(self) -> None:
        parsed = parse_onebot_message(
            [{"type": "at", "data": {"qq": "10001"}}],
            self_id="10001",
            bot_name="银手",
        )
        self.assertTrue(parsed.mentioned_me)
        self.assertEqual(parsed.text, "银手")

        parsed2 = parse_onebot_message(
            [
                {"type": "reply", "data": {"id": "778899"}},
                {"type": "text", "data": {"text": "看看这个"}},
                {"type": "image", "data": {"url": "https://multimedia.nt.qq.com.cn/a.png"}},
            ],
            self_id="10001",
            bot_name="银手",
        )
        self.assertEqual(parsed2.reply_id, "778899")
        self.assertTrue(parsed2.has_media)
        self.assertEqual(len(parsed2.files), 1)

        uri = render_qr_data_uri("https://xui.ptlogin2.qq.com/ssl/ptqrshow?t=1")
        self.assertTrue(uri.startswith("data:image/svg+xml;base64,"))
        self.assertEqual(render_qr_data_uri("data:image/svg+xml;base64,PHN2Zz4="), "")

    async def test_ssrf_guard_group_boundary_and_sticker_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            await validate_media_url("http://127.0.0.1:9999/secret.png")
        with self.assertRaises(ValueError):
            await validate_media_url("https://evil.example.com/a.png")
        self.assertTrue(
            await validate_media_url(
                "http://127.0.0.1:18787/files/a.png",
                allowed_http_origin=("http", "127.0.0.1", 18787),
            )
        )

        bridge = SimpleNamespace(
            call_api=AsyncMock(
                return_value={
                    "message_id": 555,
                    "message_type": "group",
                    "group_id": 999999,
                    "user_id": 88888,
                    "sender": {"nickname": "路人"},
                    "message": [{"type": "text", "data": {"text": "秘密消息"}}],
                }
            )
        )
        with tempfile.TemporaryDirectory() as td:
            sender = OneBotSender(bridge, Path(td))
            self.assertIsNone(await sender.lookup_message("111111", "555"))
            info = await sender.lookup_message("999999", "555")
            assert info is not None
            self.assertEqual(info["speaker"], "路人")
            self.assertEqual(info["text"], "秘密消息")

            # Path traversal sticker reference MUST be rejected on send
            sender.stickers = {"evil": "../../etc/passwd"}
            with self.assertRaises(ValueError):
                await sender("group", "999999", {"action": "sticker", "id": "evil"})

    async def test_generic_webhook_platform_end_to_end_on_bot_engine(self) -> None:
        raw_body = json.dumps({"text": "hello"}).encode("utf-8")
        secret = "wh-secret-xyz"
        good_sig = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook_signature(raw_body, secret=secret, signature_header=good_sig))
        self.assertFalse(verify_webhook_signature(raw_body, secret=secret, signature_header="sha256=deadbeef"))
        self.assertTrue(verify_webhook_signature(raw_body, secret=secret, auth_header=f"Bearer {secret}"))

        with tempfile.TemporaryDirectory() as td:
            # Non-numeric room ID ("room:alpha-team") & non-numeric user ID ("usr_alice") work seamlessly!
            panel = CharacterPanel(Path(td), platform="generic_webhook")
            panel.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("早安", "早啊今天精神不错", "u1", 1000),
                    ("早安", "咖啡买好了没", "u1", 1005),
                ],
            )
            rev, st = panel.state()
            st["enabled_groups"] = ["room:alpha-team"]
            st["live_reply"] = True
            st["auto_collect"] = {"enabled": True, "targets": ["usr_bob"]}
            panel.save(rev, st)

            store = ChatStateRepo(Path(td) / "state.db")
            sender = WebhookSender(
                bot_id="wh_bot",
                callback_url="",  # Local outbox mode when callback_url is empty
                outbound_token="",
                stickers_dir=Path(td) / "stickers",
            )

            class FakeEngine:
                name = "RelicWH"
                model = "mock-model"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                def embedding_base_url(self):
                    return ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": ["早啊今天精神不错", "咖啡买好了没"], "mood": "轻松"}

                async def decide(self, rows, direct, **kw):
                    hits = kw.get("corpus_hits") or []
                    return {
                        "action": "reply",
                        "bubbles": [h["reply"] for h in hits[:2]],
                        "source": "corpus",
                        "via": "model",
                    }

            driver = get_platform_driver("generic_webhook")
            self.assertIsInstance(driver, GenericWebhookDriver)
            bot = BotEngine(
                store,
                FakeEngine(),
                sender,
                owner="usr_admin",
                self_id="bot_acct_01",
                name="RelicWH",
                bot_id="wh_bot",
                platform="generic_webhook",
                driver=driver,
            )
            bot.panel = panel

            with patch.object(bot_mod, "DIRECT_DELAY", 0.01), patch.object(bot_mod, "BUBBLE_INTERVAL", 0.0):
                ev = webhook_event_to_incoming(
                    {
                        "self_id": "bot_acct_01",
                        "chat_type": "group",
                        "chat_id": "room:alpha-team",
                        "chat_name": "Alpha 研发频道",
                        "message_id": "msg_001",
                        "sender_id": "usr_alice",
                        "sender_name": "Alice",
                        "text": "早安",
                        "mentioned_bot": True,
                    },
                    bound_self_id="bot_acct_01",
                    bot_name="RelicWH",
                )
                assert ev is not None
                bot.receive(ev)
                await asyncio.gather(*list(bot.jobs | bot.bg_jobs))

            self.assertEqual(len(sender.outbox), 2)
            self.assertEqual(sender.outbox[0]["chat_id"], "room:alpha-team")
            self.assertEqual(sender.outbox[0]["reply_to_id"], "msg_001")
            self.assertEqual(
                {sender.outbox[0]["text"], sender.outbox[1]["text"]},
                {"早啊今天精神不错", "咖啡买好了没"},
            )
            store.close()

    async def test_group_private_key_isolation_prebind_validation_and_quote_verification(self) -> None:
        # 1. Group chat_id starting with "private:" MUST be rejected in both parser and settings whitelist
        spoofed = webhook_event_to_incoming(
            {
                "self_id": "bot_1",
                "chat_type": "group",
                "chat_id": "private:usr_admin",
                "message_id": "m_spoof",
                "sender_id": "usr_mallory",
                "text": "试图污染管理员私聊上下文",
            }
        )
        self.assertIsNone(spoofed)

        # Non-finite or boolean timestamps rejected
        self.assertIsNone(
            webhook_event_to_incoming(
                {
                    "self_id": "bot_1",
                    "chat_type": "group",
                    "chat_id": "room:dev",
                    "message_id": "m_nan",
                    "sender_id": "usr_1",
                    "text": "hi",
                    "timestamp": float("nan"),
                }
            )
        )
        self.assertIsNone(
            webhook_event_to_incoming(
                {
                    "self_id": "bot_1",
                    "chat_type": "group",
                    "chat_id": "room:dev",
                    "message_id": "m_bool",
                    "sender_id": "usr_1",
                    "text": "hi",
                    "timestamp": True,
                }
            )
        )

        with tempfile.TemporaryDirectory() as td:
            panel = CharacterPanel(Path(td) / "p1", platform="generic_webhook")
            rev, st = panel.state()
            st["enabled_groups"] = ["private:usr_admin"]
            with self.assertRaises(ValueError):
                panel.save(rev, st)

            # 2. Empty platform_config JSON string on entry starts cleanly; invalid event never binds identity!
            reg = RegistryRepo(Path(td) / "reg")
            reg.register(
                "wh_unbound",
                "未绑定Webhook",
                platform="generic_webhook",
                platform_config={"inbound_secret": "s1"},
            )
            # Also verify raw entry without platform_config_dict works on GenericWebhookDriver
            driver = GenericWebhookDriver()
            conn, wh_sender = driver.create_runtime_transport(
                entry={"bot_id": "wh_raw", "platform_config": "{}"},
                stickers_dir=Path(td) / "stk",
                on_raw_event=lambda _e: None,
                on_status=lambda _s: None,
                on_connected=lambda: None,
                verify_identity=lambda _u: True,
            )
            conn.stop()
            self.assertFalse(wh_sender.allow_local_outbox)

            mgr = BotManager(reg, auto_connect=True)
            await mgr.start_background()
            try:
                # Invalid event (empty text) with self_id="attacker_id" must NOT bind self_id!
                r_bad = await mgr.ingest_webhook_event(
                    "wh_unbound",
                    {
                        "self_id": "attacker_id",
                        "chat_type": "group",
                        "chat_id": "room:ok",
                        "message_id": "m_empty",
                        "sender_id": "u1",
                        "text": "   ",
                    },
                )
                self.assertFalse(r_bad["accepted"])
                self.assertEqual(reg.get_bound_account("wh_unbound"), "")

                # Event missing self_id cannot enter unbound bot
                r_noself = await mgr.ingest_webhook_event(
                    "wh_unbound",
                    {
                        "chat_type": "group",
                        "chat_id": "room:ok",
                        "message_id": "m_noself",
                        "sender_id": "u1",
                        "text": "你好",
                    },
                )
                self.assertFalse(r_noself["accepted"])
                self.assertEqual(reg.get_bound_account("wh_unbound"), "")

                # Valid event binds self_id; duplicate message_id replay returns accepted=False
                wp = mgr.get_panel_cached("wh_unbound")
                wrev, wst = wp.state()
                wst["enabled_groups"] = ["room:ok"]
                wp.save(wrev, wst)

                valid_ev = {
                    "self_id": "real_bot_id",
                    "chat_type": "group",
                    "chat_id": "room:ok",
                    "message_id": "m_valid_1",
                    "sender_id": "u1",
                    "text": "真正合法的首条消息",
                }
                r_ok = await mgr.ingest_webhook_event("wh_unbound", valid_ev)
                self.assertTrue(r_ok["accepted"])
                self.assertEqual(reg.get_bound_account("wh_unbound"), "real_bot_id")

                r_dup = await mgr.ingest_webhook_event("wh_unbound", valid_ev)
                self.assertFalse(r_dup["accepted"])

                # Same message_id in a DIFFERENT chat room must NOT be treated as a duplicate!
                wrev2, wst2 = wp.state()
                wst2["enabled_groups"] = ["room:ok", "room:other"]
                wp.save(wrev2, wst2)
                other_room_ev = dict(valid_ev, chat_id="room:other")
                r_other = await mgr.ingest_webhook_event("wh_unbound", other_room_ev)
                self.assertTrue(r_other["accepted"])
            finally:
                await mgr.stop_all()

            # 3. OneBotSender.lookup_message rejects mismatched returned message_id
            bad_bridge = SimpleNamespace(
                call_api=AsyncMock(
                    return_value={
                        "message_id": 999,
                        "message_type": "group",
                        "group_id": 123456,
                        "user_id": 888,
                        "sender": {"nickname": "本人"},
                        "message": "spoof",
                    }
                )
            )
            ob_sender = OneBotSender(bad_bridge, Path(td) / "stk2")
            self.assertIsNone(await ob_sender.lookup_message("123456", "555"))

            # 4. OneBotBridge _handle_ws cleanup consumes pending futures & cancelled verify task cleanly
            async def _slow_verify(probe):
                await probe("get_login_info", timeout=5)
                return True

            class _ClosingWS:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    await asyncio.sleep(0.02)
                    raise StopAsyncIteration

                async def send(self, _data):
                    return None

                async def close(self, *_a):
                    return None

            br = OneBotBridge("ws://127.0.0.1:9", verify_connection=_slow_verify)
            await br._handle_ws(_ClosingWS())
