import asyncio
import base64
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import websockets
from PIL import Image

from app import _worker_env, create_app, prune_all_message_stores
from bot import Bot, Store, search_corpus_for_rows
from engine import Engine, extract_json_object, make_openai_client, parse
from importer import (
    extract_pairs,
    extract_quote_candidates,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
    parse_chat_log,
)
from onebot import (
    OneBotBridge,
    OneBotSender,
    _SameOriginWSConnect,
    parse_emoji_like_notice,
    parse_onebot_message,
    validate_media_url,
)
from registry import Registry
from panel_store import digest
from retrieval import (
    COOLDOWN, diversify_candidates, enrich_corpus, hybrid_recall, rrf, sample_local,
    unit_vector, vector_top,
)
from worker import Binding

BOT_ID = "qq_testbot"
OTHER_ID = "qq_other"
ORIGIN = "http://127.0.0.1:18785"


def make_png_bytes(color=(30, 120, 90)):
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def ob_msg(
    message,
    *,
    private=True,
    uid=10001,
    gid=20001,
    mid="m1",
    self_id=99999,
    nickname="群友甲",
):
    ev = {
        "post_type": "message",
        "message_type": "private" if private else "group",
        "user_id": uid,
        "self_id": self_id,
        "message_id": mid,
        "message": message if isinstance(message, list) else [{"type": "text", "data": {"text": message}}],
        "sender": {"user_id": uid, "nickname": nickname},
    }
    if not private:
        ev["group_id"] = gid
    return ev


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class NapCatAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_webui_reauth(self):
        import httpx
        from napcat_webui import NapCatWebUIClient

        base = "http://127.0.0.1:6199"
        client = NapCatWebUIClient()
        requests = []

        def respond(request):
            requests.append((request.url.path, request.headers.get("Authorization")))
            if request.url.path == "/api/auth/login":
                credential = "old" if len(requests) == 1 else "new"
                return httpx.Response(200, json={"code": 0, "data": {"Credential": credential}})
            if request.url.path.endswith("/RefreshQRcode") and request.headers.get("Authorization") == "Bearer new":
                return httpx.Response(200, json={"code": 0, "data": {"ok": True}})
            return httpx.Response(200, json={"code": -1, "message": "Unauthorized"})

        make_client = httpx.AsyncClient

        def mock_client(**kwargs):
            return make_client(transport=httpx.MockTransport(respond), **kwargs)

        with patch("napcat_webui.httpx.AsyncClient", side_effect=mock_client):
            await client._webui_auth(base, "secret")
            result = await client._webui_post(base, "secret", "QQLogin/RefreshQRcode")
            self.assertEqual(result, {"ok": True})
            self.assertEqual(
                requests,
                [
                    ("/api/auth/login", None),
                    ("/api/QQLogin/RefreshQRcode", "Bearer old"),
                    ("/api/auth/login", None),
                    ("/api/QQLogin/RefreshQRcode", "Bearer new"),
                ],
            )
            with self.assertRaisesRegex(RuntimeError, "Unauthorized"):
                await client._webui_post(base, "secret", "QQLogin/CheckLoginStatus")
            self.assertEqual(
                requests[4:],
                [
                    ("/api/QQLogin/CheckLoginStatus", "Bearer new"),
                    ("/api/auth/login", None),
                    ("/api/QQLogin/CheckLoginStatus", "Bearer new"),
                ],
            )


class QQBotTunerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.reg = Registry(d.name)
        self.workers = Mock()

        async def fake_tester(base_url, api_key, model):
            return {"ok": True, "latency_ms": 12, "reply": "OK"}

        self.client = create_app(self.reg, self.workers, ORIGIN, api_tester=fake_tester).test_client()
        self.key = self.reg.login_link()
        self.assertEqual(self.post("/login", {"key": self.key}).status_code, 200)
        self.assertEqual(
            self.post(
                "/connect",
                {
                    "bot_id": BOT_ID,
                    "name": "阿橘",
                    "mode": "ws_client",
                    "ws_url": "ws://127.0.0.1:3001",
                    "access_token": "secret-token-xyz",
                    "self_id": "99999",
                },
            ).status_code,
            200,
        )
        self.panel = self.reg.panel(BOT_ID)
        self.store = Store(self.panel.folder / "state.db")
        self.addCleanup(self.store.db.close)
        self.send = AsyncMock(return_value="sent_1")
        self.send.stickers = {}
        self.send.download = AsyncMock(return_value=make_png_bytes())
        self.engine = Engine("阿橘", lambda: {})
        self.bot = Bot(self.store, self.engine, self.send, None, "99999", {"*"}, "阿橘")
        self.bot.panel = self.panel
        self.binding = Binding(self.reg, BOT_ID, self.bot)
        self.path = f"/b/{BOT_ID}/"

    def post(self, path, body):
        return self.client.post(
            path, json=body, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Tuner": "1"}
        )

    def get(self, path):
        return self.client.get(path, base_url=ORIGIN)

    def bind(self, owner="10001"):
        code = self.post(self.path + "pair", {}).json["code"]
        self.binding.handle_event(ob_msg("绑定后台 " + code, private=True, uid=int(owner), mid="pair1"))
        self.assertEqual(self.bot.owner, owner)

    def test_auth_and_csrf(self):
        self.assertEqual(self.post("/login", {"key": self.key}).status_code, 401)
        self.assertEqual(self.client.post("/connect", base_url=ORIGIN, json={}).status_code, 403)
        self.assertEqual(self.client.get("/bots", base_url="http://evil.local").status_code, 403)
        bots_resp = self.get("/bots")
        self.assertEqual(bots_resp.status_code, 200)
        self.assertNotIn("secret-token-xyz", bots_resp.text)
        self.assertEqual(self.post("/logout", {}).status_code, 200)
        for path in ("/bots", "/api-config", self.path + "state"):
            self.assertEqual(self.get(path).status_code, 401)

    def test_connect_validation_and_direct_owner(self):
        self.assertEqual(
            self.post("/connect", {"bot_id": "../bad", "ws_url": "ws://127.0.0.1:3001"}).status_code,
            400,
        )
        self.assertEqual(
            self.post("/connect", {"bot_id": OTHER_ID, "ws_url": "http://127.0.0.1:3001"}).status_code,
            400,
        )
        r = self.post(
            "/connect",
            {
                "bot_id": OTHER_ID,
                "name": "二号机",
                "mode": "ws_server",
                "ws_url": "ws://127.0.0.1:18786/onebot/v11/ws",
                "owner": "123456",
            },
        )
        self.assertEqual(r.status_code, 200)
        card = next(b for b in self.get("/bots").json["bots"] if b["bot_id"] == OTHER_ID)
        self.assertTrue(card["bound"])
        self.assertEqual(card["owner"], "123456")

    def test_private_pair_and_expiry(self):
        code = self.reg.issue(BOT_ID)
        # Pairing in group chat must be ignored
        self.binding.handle_event(ob_msg("绑定后台 " + code, private=False, uid=10001, mid="g_pair"))
        self.assertIsNone(self.reg.get(BOT_ID)["owner"])
        # Non-bound private message ignored
        self.binding.handle_event(ob_msg("你好", private=True, uid=10001, mid="p_before"))
        self.assertFalse(self.bot.jobs)
        # Proper private pair succeeds
        self.binding.handle_event(ob_msg("绑定后台 " + code, private=True, uid=10001, mid="p_pair"))
        self.assertEqual(self.bot.owner, "10001")
        self.assertFalse(self.reg.claim(BOT_ID, code, "20002"))
        # Non-owner private messages ignored
        self.binding.handle_event(ob_msg("你好", private=True, uid=20002, mid="p_stranger"))
        self.assertFalse(self.bot.jobs)

    async def test_group_at_reply_and_mute_command(self):
        self.bind()
        # Plain link drop should not schedule a response
        self.binding.handle_event(ob_msg("https://example.com/news", private=False, uid=20002, mid="g_link"))
        self.assertFalse(self.bot.jobs)

        # @bot in group triggers quote_reply
        self.binding.handle_event(
            ob_msg(
                [
                    {"type": "at", "data": {"qq": "99999"}},
                    {"type": "text", "data": {"text": " 今晚谁自愿加班？"}},
                ],
                private=False,
                uid=20002,
                mid="g_at",
            )
        )
        await asyncio.gather(*self.bot.jobs)
        self.assertEqual(self.send.await_count, 1)
        call = self.send.await_args
        self.assertEqual(call.args[0], "group")
        self.assertEqual(call.args[1], "20001")
        self.assertEqual(call.args[2]["action"], "quote_reply")
        self.assertEqual(call.args[2]["target"], "g_at")

        # Owner mute command silences the group
        self.send.reset_mock()
        self.binding.handle_event(ob_msg("阿橘 静音 30m", private=False, uid=10001, mid="g_mute"))
        self.binding.handle_event(
            ob_msg(
                [{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": " 还在吗"}}],
                private=False,
                uid=20002,
                mid="g_during_mute",
            )
        )
        self.assertFalse(self.bot.jobs)

        # Owner unmute command restores responses
        self.binding.handle_event(ob_msg("阿橘 解除静音", private=False, uid=10001, mid="g_unmute"))
        self.binding.handle_event(ob_msg("阿橘 你好", private=False, uid=20002, mid="g_after_unmute"))
        await asyncio.gather(*self.bot.jobs)
        self.assertEqual(self.send.await_count, 1)

    def test_chat_log_parsers_all_formats(self):
        qq_txt = """
消息记录（此消息记录为文本格式）
================================================================
2025-05-01 21:00:01 张三(10001)
今晚打瓦还是打农？
2025-05-01 21:00:12 某群友(10002)
打瓦不如睡觉
梦里什么段位都有
2025-05-01 21:01:00 张三(10001)
明天早八起得来吗
2025-05-01 21:01:15 某群友(10002)
闹钟响的时候我灵魂已经出窍了
"""
        fmt, recs = parse_chat_log(qq_txt)
        self.assertEqual(fmt, "qq_txt")
        self.assertEqual(len(recs), 4)
        pairs = extract_pairs(recs, target_speakers="10002")
        self.assertEqual(len(pairs), 2)
        self.assertIn("打瓦不如睡觉\n梦里什么段位都有", pairs[0][1])

        onebot_json = json.dumps(
            {
                "status": "ok",
                "data": {
                    "messages": [
                        {
                            "time": 1714560000,
                            "user_id": 10001,
                            "sender": {"nickname": "张三"},
                            "message": [{"type": "text", "data": {"text": "午饭吃啥"}}],
                        },
                        {
                            "time": 1714560015,
                            "user_id": 10002,
                            "sender": {"card": "老王"},
                            "message": "[CQ:at,qq=10001,name=张三] 吃空气，环保",
                        },
                    ]
                },
            }
        )
        fmt_j, recs_j = parse_chat_log(onebot_json, filename="history.json")
        self.assertEqual(fmt_j, "json")
        self.assertEqual(len(recs_j), 2)
        self.assertEqual(recs_j[1].speaker, "老王")
        self.assertIn("吃空气，环保", recs_j[1].text)

        csv_data = "time,speaker,text\n2025-05-01 10:00:00,甲,需求又改了\n2025-05-01 10:00:20,乙,产品经理的灵感总是凌晨降临\n"
        fmt_c, recs_c = parse_chat_log(csv_data, filename="chat.csv")
        self.assertEqual(fmt_c, "csv")
        self.assertEqual(len(extract_pairs(recs_c, target_speakers="乙")), 1)
        quotes = extract_quote_candidates(recs_c, target_speakers="乙")
        self.assertEqual(quotes, ["产品经理的灵感总是凌晨降临"])

    async def test_import_api_and_corpus_selection(self):
        sample = """
2025-05-01 21:00:01 群友A(10001)
今晚开黑打排位吗
2025-05-01 21:00:10 老王(10002)
别叫我，我已经在泉水里泡澡了
2025-05-01 21:05:00 群友A(10001)
周末去哪玩比较好
2025-05-01 21:05:20 老王(10002)
床上两日游，含早不含醒
"""
        prev = self.post(
            self.path + "import/preview",
            {"content": sample, "filename": "group.txt", "target_speaker": "10002"},
        )
        self.assertEqual(prev.status_code, 200)
        self.assertEqual(prev.json["pair_count"], 2)

        applied = self.post(
            self.path + "import/apply",
            {
                "content": sample,
                "filename": "group.txt",
                "target_speaker": "10002",
                "import_corpus": True,
                "import_quotes": True,
            },
        )
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(applied.json["pairs_added"], 2)
        self.assertEqual(applied.json["quotes_added"], 2)
        batch_id = applied.json["batch_id"]

        # Live simulation without API picks imported original line locally
        sim = self.post(
            self.path + "simulate",
            {"message": "今晚开黑打排位吗", "scope": "0", "direct": True, "use_model": False},
        )
        self.assertEqual(sim.status_code, 200)
        self.assertEqual(sim.json["action"]["action"], "reply")
        self.assertEqual(sim.json["action"]["source"], "corpus_local")
        self.assertEqual(sim.json["action"]["bubbles"], ["别叫我，我已经在泉水里泡澡了"])

        # Delete batch removes corpus entries cleanly
        del_r = self.post(self.path + "corpus/delete", {"batch_id": batch_id})
        self.assertEqual(del_r.status_code, 200)
        self.assertEqual(del_r.json["corpus"]["total_pairs"], 0)

    def test_model_parse_and_fenced_json(self):
        cfg = self.panel.snapshot("0")
        corpus_map = {
            "c01": {"trigger": "今晚加班吗", "reply": "我精神上在线", "speaker": "老王"},
            "c02": {"reply": "肉体已下班", "speaker": "老王"},
        }
        obj = extract_json_object('```json\n{"action": "corpus", "ids": ["c01", "c02"]}\n```')
        act = parse(obj, cfg, "m9", {"reply", "react"}, corpus_map=corpus_map)
        self.assertEqual(act["source"], "corpus")
        self.assertEqual(act["bubbles"], ["我精神上在线", "肉体已下班"])
        self.assertIsNone(parse({"action": "riff", "lines": ["编一句"]}, cfg, "m9", {"reply"}))

        # Reaction target always pins to trusted message ID
        react_act = parse({"action": "react", "id": "DOGE", "target": "fake_id"}, cfg, "m9", {"react"})
        self.assertEqual(react_act["target"], "m9")

    async def test_sticker_upload_and_owner_private_cache(self):
        # Web upload
        b64 = base64.b64encode(make_png_bytes((200, 80, 40))).decode("ascii")
        up = self.post(self.path + "sticker/upload", {"data_base64": "data:image/png;base64," + b64})
        self.assertEqual(up.status_code, 200)
        aid = up.json["id"]
        thumb = self.get(self.path + "asset/" + aid)
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.mimetype, "image/jpeg")

        # Save into sticker bank and verify sticker trigger
        st = self.get(self.path + "state").json
        st["state"]["bank"][1].append({"id": aid, "text": "狗头", "on": True})
        self.assertEqual(self.post(self.path + "save", {"rev": st["rev"], "state": st["state"]}).status_code, 200)
        act = await self.engine.decide(
            [("m1", "本人", "来个狗头表情包")], True, config=self.panel.snapshot("0")
        )
        self.assertEqual(act, {"action": "sticker", "id": aid, "via": "local"})

        # Owner private image message auto-caches locally
        self.bind()
        self.binding.handle_event(
            ob_msg(
                [{"type": "image", "data": {"url": "https://example.invalid/pic.png", "subType": "1"}}],
                private=True,
                uid=10001,
                mid="p_img",
            )
        )
        await asyncio.gather(*self.bot.jobs)
        st2 = self.get(self.path + "state").json
        self.assertGreaterEqual(len(st2["assets"]), 2)

    def test_api_config_hot_reload_and_masking(self):
        r = self.post(
            "/api-config",
            {
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-super-secret-12345678",
                "chat_model": "deepseek-chat",
                "vision_model": "gpt-4o-mini",
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("sk-super-secret-12345678", r.text)
        self.assertTrue(r.json["api"]["ready"])
        self.assertTrue(r.json["api"]["vision_ready"])

        # Updating model without sending api_key preserves existing key
        r2 = self.post(
            "/api-config",
            {
                "base_url": "https://api.example.com/v1",
                "api_key": "",
                "chat_model": "gpt-4o-mini",
                "vision_model": "",
            },
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(self.reg.get_api_config()["api_key"], "sk-super-secret-12345678")
        self.assertEqual(self.reg.get_api_config()["chat_model"], "gpt-4o-mini")

        t = self.post("/api-config/test", {})
        self.assertEqual(t.status_code, 200)
        self.assertTrue(t.json["ok"])

    def test_onebot_parsing_helpers(self):
        parsed = parse_onebot_message(
            "[CQ:reply,id=88][CQ:at,qq=99999] 看这个 [CQ:image,url=https://a.test/1.png,subType=1]",
            self_id="99999",
            bot_name="阿橘",
        )
        self.assertTrue(parsed.mentioned_me)
        self.assertEqual(parsed.reply_id, "88")
        self.assertEqual(parsed.files, [("sticker", "https://a.test/1.png")])

        notice = {
            "post_type": "notice",
            "notice_type": "group_msg_emoji_like",
            "group_id": 20001,
            "user_id": 10001,
            "message_id": 555,
            "likes": [{"emoji_id": "277", "count": 1}],
            "is_add": True,
        }
        self.assertEqual(
            parse_emoji_like_notice(notice), ("20001", "10001", "555", "DOGE", True)
        )

    async def test_onebot_reverse_ws_loopback_and_rpc(self):
        port = free_port()
        ws_url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        received = asyncio.Event()
        connected = asyncio.Event()
        got_events = []

        bridge = OneBotBridge(
            "ws_server",
            ws_url,
            access_token="tok123",
            on_event=lambda ev: (got_events.append(ev), received.set()),
            on_connected=lambda: asyncio.sleep(0, result=connected.set()),
        )
        server_task = asyncio.create_task(bridge.run())
        try:
            # Wait briefly until server accepts connection
            client_ws = None
            for _ in range(30):
                try:
                    client_ws = await websockets.connect(
                        ws_url, additional_headers={"Authorization": "Bearer tok123"}
                    )
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            self.assertIsNotNone(client_ws)

            async with client_ws:
                await asyncio.wait_for(connected.wait(), timeout=3)
                # Simulate NapCat sending an incoming group message event
                await client_ws.send(json.dumps(ob_msg("测试反向连接", private=False, mid="rv1")))
                await asyncio.wait_for(received.wait(), timeout=3)
                self.assertEqual(got_events[0]["message_id"], "rv1")

                # Simulate OneBotSender calling send_group_msg over the reverse WS
                sender = OneBotSender(bridge, self.panel.folder / "stickers")
                send_task = asyncio.create_task(
                    sender("group", "20001", {"action": "reply"}, "收到反向消息", 0)
                )
                req_raw = await asyncio.wait_for(client_ws.recv(), timeout=3)
                req = json.loads(req_raw)
                self.assertEqual(req["action"], "send_group_msg")
                self.assertEqual(req["params"]["group_id"], 20001)
                await client_ws.send(
                    json.dumps({"status": "ok", "retcode": 0, "data": {"message_id": 7788}, "echo": req["echo"]})
                )
                mid = await asyncio.wait_for(send_task, timeout=3)
                self.assertEqual(mid, "7788")
        finally:
            bridge.stop()
            await asyncio.wait_for(server_task, timeout=3)

    def test_bot_id_case_canonicalization_and_reverse_ws_token_policy(self):
        # Case-insensitive reserved demo check
        self.assertEqual(
            self.post("/connect", {"bot_id": "Demo", "ws_url": "ws://127.0.0.1:3001"}).status_code,
            400,
        )
        # Mixed-case ID canonicalizes to lowercase
        r1 = self.post(
            "/connect",
            {"bot_id": "MyBot", "name": "一号", "ws_url": "ws://127.0.0.1:3001"},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json["bot_id"], "mybot")
        # Non-loopback reverse WS requires >=8 char access token
        r_bad = self.post(
            "/connect",
            {
                "bot_id": "lan_bot",
                "mode": "ws_server",
                "ws_url": "ws://0.0.0.0:18786/onebot/v11/ws",
                "access_token": "short",
            },
        )
        self.assertEqual(r_bad.status_code, 400)
        r_ok = self.post(
            "/connect",
            {
                "bot_id": "lan_bot",
                "mode": "ws_server",
                "ws_url": "ws://0.0.0.0:18786/onebot/v11/ws",
                "access_token": "long-secret-token",
            },
        )
        self.assertEqual(r_ok.status_code, 200)

    def test_exact_speaker_match_and_no_silent_truncation(self):
        sample = "问号：你好呀\n小明：早上好\n问号：今天去哪儿\n小明同学：买菜去"
        fmt, recs = parse_chat_log(sample)
        self.assertEqual(len(recs), 4)
        pairs = extract_pairs(recs, target_speakers="小明")
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][1], "早上好")
        self.assertEqual(extract_quote_candidates(recs, target_speakers="小明"), ["早上好"])

        # Oversized single line (>180 chars) is rejected rather than silently truncated
        long_line = "哈" * 200
        long_sample = f"甲：说点啥\n乙：{long_line}\n甲：再来一句\n乙：这句短"
        _, recs2 = parse_chat_log(long_sample)
        pairs2 = extract_pairs(recs2, target_speakers="乙")
        self.assertEqual(len(pairs2), 1)
        self.assertEqual(pairs2[0][1], "这句短")

    def test_atomic_import_and_tab_sanitization(self):
        # Tab inside quote must sanitize cleanly without HTTP 500
        r_tab = self.post(
            self.path + "import/apply",
            {"content": "甲: 今晚吃什么\n乙: 吃\t火锅", "import_corpus": True, "import_quotes": True},
        )
        self.assertEqual(r_tab.status_code, 200)
        self.assertEqual(r_tab.json["quotes_added"], 2)
        before_total = r_tab.json["corpus"]["total_pairs"]

        # Unknown seed_group must fail BEFORE committing any corpus rows
        r_fail = self.post(
            self.path + "import/apply",
            {
                "content": "甲: 明天去哪\n乙: 去公园",
                "import_corpus": True,
                "seed_group": "nonexistent_group",
            },
        )
        self.assertEqual(r_fail.status_code, 400)
        self.assertEqual(self.panel.list_batches()["total_pairs"], before_total)

    def test_full_corpus_search_beyond_12000(self):
        demo_panel = self.reg.panel("demo")
        rows = [("唯一的老问题测试", "绝对能搜到的老原话", "老王", 0)] + [
            (f"日常闲聊编号{i}", f"普通回复{i}", "群友", 0) for i in range(12500)
        ]
        demo_panel.import_corpus("big.txt", "qq_txt", rows)
        hits = demo_panel.search_corpus("唯一的老问题测试", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["reply"], "绝对能搜到的老原话")

    def test_demo_privacy_and_fallback_reporting(self):
        self.reg.save_api_config("https://model.invalid/v1", "sk-test-key-9999", "test-model", "")
        demo_panel = self.reg.panel("demo")
        demo_panel.import_corpus("demo.txt", "qq_txt", [("周末去哪玩", "肯定去爬山", "张三", 0)])

        calls = []

        class FailingClient:
            def __init__(self, **kw):
                self.chat = NS(completions=self)

            async def create(self, **kwargs):
                calls.append(kwargs)
                raise TimeoutError("boom")

            async def close(self):
                pass

        with patch("openai.AsyncOpenAI", FailingClient):
            # Demo simulation stays strictly local by default (no external call made)
            r_demo = self.post(
                "/b/demo/simulate",
                {"message": "周末去哪玩", "direct": True, "use_model": True},
            )
            self.assertEqual(r_demo.status_code, 200)
            self.assertEqual(len(calls), 0)
            self.assertFalse(r_demo.json["used_model"])
            self.assertFalse(r_demo.json["fallback"])

            # A configured model timeout must not trigger a lexical guess.
            self.panel.import_corpus("bot.txt", "qq_txt", [("周末去哪玩", "肯定去爬山", "张三", 0)])
            r_bot = self.post(
                self.path + "simulate",
                {"message": "周末去哪玩", "direct": True, "use_model": True},
            )
            self.assertEqual(r_bot.status_code, 200)
            self.assertEqual([call["max_tokens"] for call in calls], [420, 360])
            self.assertFalse(r_bot.json["used_model"])
            self.assertTrue(r_bot.json["fallback"])
            self.assertEqual(r_bot.json["action"], {"action": "silent", "via": "unavailable"})

    async def test_reverse_ws_origin_rejection_and_single_active_connection(self):
        port = free_port()
        ws_url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        bridge = OneBotBridge("ws_server", ws_url, access_token="tok12345")
        server_task = asyncio.create_task(bridge.run())
        try:
            # Wait for server ready
            ws1 = None
            for _ in range(30):
                try:
                    ws1 = await websockets.connect(
                        ws_url, additional_headers={"Authorization": "Bearer tok12345"}
                    )
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            self.assertIsNotNone(ws1)

            # Browser-originated handshake with Origin header must be rejected
            async with websockets.connect(
                ws_url,
                additional_headers={
                    "Authorization": "Bearer tok12345",
                    "Origin": "https://evil.example",
                },
            ) as browser_ws:
                with self.assertRaises(websockets.ConnectionClosed):
                    await asyncio.wait_for(browser_ws.recv(), timeout=2)

            # Second valid client replaces ws1 and closes ws1 cleanly
            async with websockets.connect(
                ws_url, additional_headers={"Authorization": "Bearer tok12345"}
            ) as ws2:
                with self.assertRaises(websockets.ConnectionClosed):
                    await asyncio.wait_for(ws1.recv(), timeout=2)
                # RPC on ws2 works even after ws1 closed
                call_task = asyncio.create_task(bridge.call_api("get_login_info"))
                req = json.loads(await asyncio.wait_for(ws2.recv(), timeout=2))
                await ws2.send(
                    json.dumps({"status": "ok", "retcode": 0, "data": {"user_id": 42}, "echo": req["echo"]})
                )
                self.assertEqual(await asyncio.wait_for(call_task, timeout=2), {"user_id": 42})
        finally:
            bridge.stop()
            await asyncio.wait_for(server_task, timeout=3)

    async def test_forward_ws_stop_closes_active_socket(self):
        got_events = []
        connected = asyncio.Event()
        server_ws_fut = asyncio.get_running_loop().create_future()

        async def mock_napcat(ws):
            if not server_ws_fut.done():
                server_ws_fut.set_result(ws)
            await ws.wait_closed()

        async with websockets.serve(mock_napcat, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            bridge = OneBotBridge(
                "ws_client",
                f"ws://127.0.0.1:{port}",
                on_status=lambda s: connected.set() if s == "已连接" else None,
                on_event=lambda ev: got_events.append(ev),
            )
            run_task = asyncio.create_task(bridge.run())
            await asyncio.wait_for(connected.wait(), timeout=2)
            bridge.stop()
            # Active forward socket must terminate promptly without waiting for peer close
            await asyncio.wait_for(run_task, timeout=2)
            self.assertEqual(got_events, [])

    async def test_openai_client_env_isolation(self):
        with patch.dict(
            "os.environ",
            {
                "OPENAI_CUSTOM_HEADERS": "X-Review: leak-test",
                "OPENAI_ORG_ID": "org-leak",
                "OPENAI_PROJECT_ID": "proj-leak",
            },
        ):
            client = make_openai_client("sk-local-only", "https://example.invalid/v1")
            try:
                from openai import Omit

                headers = {k.lower(): v for k, v in client.default_headers.items()}
                self.assertNotIn("x-review", headers)
                self.assertIsNone(client.organization)
                self.assertIsNone(client.project)
                self.assertIsInstance(headers.get("openai-organization"), Omit)
                self.assertIsInstance(headers.get("openai-project"), Omit)
            finally:
                await client.close()

    def test_api_key_origin_isolation_and_clear_env_override(self):
        with patch.dict(
            "os.environ",
            {
                "TUNER_BASE_URL": "https://provider-a.example/v1",
                "TUNER_API_KEY": "sk-env-secret-1234",
                "TUNER_MODEL": "env-chat",
                "TUNER_VISION_MODEL": "env-vision",
            },
        ):
            # Initial config inherits env before first panel save
            self.assertEqual(self.reg.get_api_config()["vision_model"], "env-vision")

            # Changing provider origin without supplying a new key must be rejected for both test & save
            r_test = self.post(
                "/api-config/test",
                {"base_url": "https://provider-b.example/v1", "api_key": "", "chat_model": "m"},
            )
            self.assertEqual(r_test.status_code, 400)
            r_save_bad = self.post(
                "/api-config",
                {"base_url": "https://provider-b.example/v1", "api_key": "", "chat_model": "m", "vision_model": ""},
            )
            self.assertEqual(r_save_bad.status_code, 400)

            # Explicit panel save clearing vision_model and key overrides env cleanly
            r_clear = self.post(
                "/api-config",
                {
                    "base_url": "https://provider-a.example/v1",
                    "api_key": "",
                    "chat_model": "panel-chat",
                    "vision_model": "",
                    "clear_key": True,
                },
            )
            self.assertEqual(r_clear.status_code, 200)
            cfg = self.reg.get_api_config()
            self.assertEqual(cfg["vision_model"], "")
            self.assertEqual(cfg["api_key"], "")
            self.assertEqual(cfg["source"], "panel")

    async def test_reserved_speaker_disambiguation_and_midflight_group_disable(self):
        self.bind()
        self.panel.seen("20001", "测试群")
        # Group member impersonating reserved names "机器人" or "本人" must be disambiguated
        self.binding.handle_event(
            ob_msg("普通聊天", private=False, uid=30003, gid=20001, mid="spoof1", nickname="机器人")
        )
        self.binding.handle_event(
            ob_msg("另一句", private=False, uid=30004, gid=20001, mid="spoof2", nickname="本人")
        )
        rows = self.store.recent("20001", group=True)
        speakers = {who for _, who, _ in rows}
        self.assertNotIn("机器人", speakers)
        self.assertNotIn("本人", speakers)

        # Disable group while a scheduled reply is pending -> must not send
        self.send.reset_mock()
        self.binding.handle_event(
            ob_msg(
                [{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": " 你好"}}],
                private=False,
                uid=20002,
                gid=20001,
                mid="midflight_at",
            )
        )
        rev, st = self.panel.state()
        st["disabled_groups"] = ["20001"]
        self.panel.save(rev, st)
        await asyncio.gather(*self.bot.jobs)
        self.assertEqual(self.send.await_count, 0)

    def test_conversation_boundary_turn_boundary_and_tsv(self):
        # Cross-group OneBot messages must never be paired together
        multi_group = json.dumps(
            [
                {"group_id": 1, "user_id": 11111, "time": 100, "message": "一群午饭吃啥"},
                {"group_id": 2, "user_id": 22222, "time": 101, "message": "二群不相关的回复"},
            ]
        )
        _, recs = parse_chat_log(multi_group, filename="events.json")
        self.assertEqual(extract_pairs(recs), [])

        # Filtered media/oversized message acts as a turn boundary and prevents fabricating merged replies
        boundary_txt = (
            "甲：周末去哪玩\n"
            "乙：我想去爬山\n"
            "甲：[图片]\n"
            "乙：明天开会\n"
        )
        _, recs2 = parse_chat_log(boundary_txt)
        pairs2 = extract_pairs(recs2, target_speakers="乙")
        self.assertEqual(len(pairs2), 1)
        self.assertEqual(pairs2[0][1], "我想去爬山")

        # TSV with comma-heavy message bodies parses by header delimiter / .tsv extension
        tsv = "speaker\ttext\n甲\t今天买了苹果,香蕉,梨,西瓜,葡萄,橘子\n乙\t水果大户,羡慕了,分我一点,谢谢\n"
        fmt, recs3 = parse_chat_log(tsv, filename="export.tsv")
        self.assertEqual(fmt, "csv")
        self.assertEqual(len(recs3), 2)
        self.assertEqual(recs3[1].speaker, "乙")

    def test_exact_match_survives_400_newer_longer_triggers(self):
        demo_panel = self.reg.panel("demo")
        rows = [("午饭吃啥", "老原话：吃黄焖鸡", "老王", 0)] + [
            (f"今天中午大家午饭吃啥呀顺便聊聊编号{i}", f"长新回复{i}", "群友", 0) for i in range(450)
        ]
        demo_panel.import_corpus("exact.txt", "qq_txt", rows)
        hits = demo_panel.search_corpus("午饭吃啥", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["reply"], "老原话：吃黄焖鸡")

    async def test_reverse_wss_rejected_and_abnormal_disconnect_status(self):
        # Registering wss:// for reverse server must be rejected
        r_wss = self.post(
            "/connect",
            {
                "bot_id": "wss_bot",
                "mode": "ws_server",
                "ws_url": "wss://127.0.0.1:18786/onebot/v11/ws",
                "access_token": "tok123456",
            },
        )
        self.assertEqual(r_wss.status_code, 400)

        # Abnormal disconnect (abrupt socket close) must transition status back to waiting
        port = free_port()
        ws_url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        statuses = []
        connected = asyncio.Event()
        waiting_again = asyncio.Event()

        def on_status(st):
            statuses.append(st)
            if st == "已连接":
                connected.set()
            elif st == "等待 NapCat 反向连接" and connected.is_set():
                waiting_again.set()

        bridge = OneBotBridge("ws_server", ws_url, access_token="tok12345", on_status=on_status)
        server_task = asyncio.create_task(bridge.run())
        try:
            ws = None
            for _ in range(30):
                try:
                    ws = await websockets.connect(
                        ws_url, additional_headers={"Authorization": "Bearer tok12345"}
                    )
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            self.assertIsNotNone(ws)
            await asyncio.wait_for(connected.wait(), timeout=2)
            # Abort underlying transport abruptly without close frame
            ws.transport.abort()
            await asyncio.wait_for(waiting_again.wait(), timeout=3)
            self.assertEqual(statuses[-1], "等待 NapCat 反向连接")
        finally:
            bridge.stop()
            await asyncio.wait_for(server_task, timeout=3)

    def test_first_endpoint_api_key_and_napcat_token_destination_guard(self):
        # Env API key without base URL must NOT be forwarded when testing a new endpoint
        with patch.dict("os.environ", {"TUNER_API_KEY": "sk-env-only", "TUNER_BASE_URL": ""}, clear=False):
            r = self.post(
                "/api-config/test",
                {"base_url": "https://new-provider.example/v1", "chat_model": "m"},
            )
            self.assertEqual(r.status_code, 400)

        # Re-registering an existing bot with a different forward WS endpoint & empty token must fail
        r_ws = self.post(
            "/connect",
            {
                "bot_id": BOT_ID,
                "name": "阿橘",
                "mode": "ws_client",
                "ws_url": "ws://evil-host.example:3001",
                "access_token": "",
            },
        )
        self.assertEqual(r_ws.status_code, 400)
        # Adding a new HTTP fallback endpoint without re-entering token must also fail
        r_http = self.post(
            "/connect",
            {
                "bot_id": BOT_ID,
                "name": "阿橘",
                "mode": "ws_client",
                "ws_url": "ws://127.0.0.1:3001",
                "http_url": "http://evil-host.example:3000",
                "access_token": "",
            },
        )
        self.assertEqual(r_http.status_code, 400)

    def test_private_peer_csv_and_qq_txt_conversation_boundaries(self):
        # Private OneBot exchange between self_id=11111 and peer=22222 stays paired; peer=33333 stays isolated
        private_exchange = json.dumps(
            [
                {"message_type": "private", "self_id": 11111, "user_id": 22222, "target_id": 11111, "time": 10, "message": "午饭吃啥"},
                {"message_type": "private", "self_id": 11111, "user_id": 11111, "target_id": 22222, "time": 12, "message": "吃火锅"},
                {"message_type": "private", "self_id": 11111, "user_id": 33333, "target_id": 11111, "time": 13, "message": "另一个人的消息"},
            ]
        )
        _, recs = parse_chat_log(private_exchange, filename="pm.json")
        pairs = extract_pairs(recs)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][0], "午饭吃啥")
        self.assertEqual(pairs[0][1], "吃火锅")

        # CSV group_id isolates groups
        csv_multi = "group_id,speaker,text\n1,甲,一群提问\n2,乙,二群回答\n"
        _, recs_csv = parse_chat_log(csv_multi, filename="multi.csv")
        self.assertEqual(extract_pairs(recs_csv), [])

        # Multi-chat QQ TXT with 消息对象 headers isolates sections
        txt_multi = (
            "消息对象: Alice\n"
            "2025-05-01 21:00:01 甲(11111)\n"
            "第一段的话\n"
            "消息对象: Bob\n"
            "2025-05-01 21:00:02 乙(22222)\n"
            "第二段的话\n"
        )
        _, recs_txt = parse_chat_log(txt_multi)
        self.assertEqual(extract_pairs(recs_txt), [])

    def test_legacy_api_config_migration_and_punctuation_exact_search(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as d:
            con = sqlite3.connect(f"{d}/registry.db")
            con.execute(
                """CREATE TABLE api_config(
                    id INTEGER PRIMARY KEY, rev INTEGER NOT NULL,
                    base_url TEXT NOT NULL DEFAULT '', api_key TEXT NOT NULL DEFAULT '',
                    chat_model TEXT NOT NULL DEFAULT '', vision_model TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0)"""
            )
            con.commit()
            con.close()
            reg2 = Registry(d)
            self.assertEqual(reg2.get_api_config()["rev"], 1)
            with reg2.db() as db:
                self.assertEqual(db.execute("SELECT embedding_model FROM api_config").fetchone()[0], "")

        # Punctuation / emoji-only exact triggers must still match
        demo_panel = self.reg.panel("demo")
        demo_panel.import_corpus("punct.txt", "lines", [("？？？", "怎么了这是", "乙", 0)])
        hits = demo_panel.search_corpus("？？？", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["reply"], "怎么了这是")

    async def test_lookup_verifies_chat_and_retention_pruning(self):
        # OneBotSender.lookup must reject messages fetched from a different chat
        bridge = Mock()
        bridge.call_api = AsyncMock(
            return_value={
                "message_type": "group",
                "group_id": 99999,
                "message": [{"type": "image", "data": {"url": "https://other.invalid/pic.png"}}],
            }
        )
        sender = OneBotSender(bridge, self.panel.folder / "stickers")
        self.assertEqual(await sender.lookup("20001", "123"), [])
        self.assertEqual(
            await sender.lookup("99999", "123"), [("image", "https://other.invalid/pic.png")]
        )

        # Expired messages (>14 days) are excluded from Panel.recent() and pruned by background cleaner
        old_ts = 1_000_000
        self.store.add("old_reply", "20001", "机器人", "过期旧回复", ts=old_ts)
        self.assertNotIn("过期旧回复", self.panel.recent())
        prune_all_message_stores(self.reg.folder)
        row = self.store.db.execute("SELECT 1 FROM messages WHERE mid='old_reply'").fetchone()
        self.assertIsNone(row)

    async def test_worker_env_isolation_and_openai_admin_key(self):
        with patch.dict(
            "os.environ",
            {
                "COMPANY_WORK_SECRET": "must-not-leak",
                "HTTP_PROXY": "http://corp.proxy:8080",
                "OPENAI_ADMIN_KEY": "sk-admin-leak",
                "OPENAI_CUSTOM_HEADERS": "X-Host: leak",
            },
        ):
            wenv = _worker_env()
            self.assertNotIn("COMPANY_WORK_SECRET", wenv)
            self.assertNotIn("HTTP_PROXY", wenv)
            self.assertNotIn("OPENAI_ADMIN_KEY", wenv)
            client = make_openai_client("sk-bot-only", "https://example.invalid/v1")
            try:
                self.assertIsNone(getattr(client, "admin_key", None))
                headers = {k.lower(): v for k, v in client.default_headers.items()}
                self.assertNotIn("x-host", headers)
            finally:
                await client.close()

    async def test_media_ssrf_guard_and_ws_cross_origin_redirect_block(self):
        with self.assertRaises(ValueError):
            await validate_media_url("http://127.0.0.1:18785/secret")
        with self.assertRaises(ValueError):
            await validate_media_url("https://internal.corp.example/img.png")

        # Cross-origin WS redirect must raise SecurityError instead of forwarding bearer headers
        from websockets.datastructures import Headers
        from websockets.exceptions import InvalidStatus, SecurityError
        from websockets.http11 import Response

        conn = _SameOriginWSConnect("ws://127.0.0.1:3001/ws", additional_headers={"Authorization": "Bearer secret"})
        resp = Response(302, "Found", Headers([("Location", "ws://evil.example:3001/ws")]))
        result = conn.process_redirect(InvalidStatus(resp))
        self.assertIsInstance(result, SecurityError)

    async def test_connection_verification_blocks_mismatched_account(self):
        port = free_port()
        ws_url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        got_events = []

        async def verify_expected_99999(probe):
            info = await probe("get_login_info", {})
            return str((info or {}).get("user_id") or "") == "99999"

        bridge = OneBotBridge(
            "ws_server",
            ws_url,
            access_token="tok12345",
            on_event=lambda ev: got_events.append(ev),
            verify_connection=verify_expected_99999,
        )
        server_task = asyncio.create_task(bridge.run())
        try:
            ws = None
            for _ in range(30):
                try:
                    ws = await websockets.connect(
                        ws_url, additional_headers={"Authorization": "Bearer tok12345"}
                    )
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            self.assertIsNotNone(ws)
            async with ws:
                # Send an event before responding to get_login_info with a WRONG QQ account
                await ws.send(json.dumps(ob_msg("不应被处理的事件", private=False, mid="bad_acct")))
                req = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
                self.assertEqual(req["action"], "get_login_info")
                await ws.send(
                    json.dumps(
                        {"status": "ok", "retcode": 0, "data": {"user_id": 88888}, "echo": req["echo"]}
                    )
                )
                with self.assertRaises(websockets.ConnectionClosed):
                    await asyncio.wait_for(ws.recv(), timeout=2)
            self.assertEqual(got_events, [])
        finally:
            bridge.stop()
            await asyncio.wait_for(server_task, timeout=3)

    async def test_private_zero_group_short_live_exact_match_and_qq_filter(self):
        # Private export with placeholder group_id=0 must still separate different contacts
        pm_zero = json.dumps(
            [
                {"message_type": "private", "group_id": 0, "self_id": 11111, "user_id": 22222, "target_id": 11111, "time": 10, "message": "问题A"},
                {"message_type": "private", "group_id": 0, "self_id": 11111, "user_id": 33333, "target_id": 11111, "time": 11, "message": "无关B"},
            ]
        )
        _, recs = parse_chat_log(pm_zero, filename="pm0.json")
        self.assertEqual(extract_pairs(recs), [])

        # Numeric QQ filter / qq: prefix must NOT match a different account whose nickname equals that QQ
        spoof_nick = json.dumps(
            [
                {"group_id": 1, "user_id": 10001, "sender": {"nickname": "甲"}, "time": 10, "message": "吃啥"},
                {"group_id": 1, "user_id": 99999, "sender": {"nickname": "10002"}, "time": 11, "message": "冒充者的回复"},
                {"group_id": 1, "user_id": 10001, "sender": {"nickname": "甲"}, "time": 20, "message": "喝啥"},
                {"group_id": 1, "user_id": 10002, "sender": {"nickname": "真老王"}, "time": 21, "message": "真老王的回复"},
            ]
        )
        _, recs2 = parse_chat_log(spoof_nick, filename="spoof.json")
        pairs_qq = extract_pairs(recs2, target_speakers="qq:10002")
        self.assertEqual(len(pairs_qq), 1)
        self.assertEqual(pairs_qq[0][1], "真老王的回复")

        # Short live message "？？？" after "哈哈" must still hit exact corpus trigger "？？？"
        self.bind()
        self.panel.import_corpus("q.txt", "lines", [("？？？", "别问，问就是玄学", "老王", 0)])
        self.binding.handle_event(ob_msg("哈哈", private=True, uid=10001, mid="short_prev"))
        await asyncio.gather(*self.bot.jobs)
        self.send.reset_mock()
        self.binding.handle_event(ob_msg("？？？", private=True, uid=10001, mid="short_q"))
        await asyncio.gather(*self.bot.jobs)
        self.assertEqual(self.send.await_args.args[3], "别问，问就是玄学")

    def test_api_test_rejects_explicit_empty_base_url_with_new_key(self):
        self.reg.save_api_config("https://old.example/v1", "sk-old-key", "old-model", "")
        r = self.post(
            "/api-config/test",
            {"base_url": "", "api_key": "sk-brand-new-key", "chat_model": "new-model"},
        )
        self.assertEqual(r.status_code, 400)

    async def test_http_fallback_verifies_account_and_rejects_self_id_reassignment(self):
        # Changing explicit self_id on an existing bot_id must be rejected
        r = self.post(
            "/connect",
            {
                "bot_id": BOT_ID,
                "name": "阿橘",
                "mode": "ws_client",
                "ws_url": "ws://127.0.0.1:3001",
                "access_token": "secret-token-xyz",
                "self_id": "88888",
            },
        )
        self.assertEqual(r.status_code, 400)

        # HTTP fallback must invoke verify_connection before sending account actions
        calls = []

        async def fake_verify(probe):
            calls.append("verify")
            return False

        bridge = OneBotBridge(
            "ws_client",
            "ws://127.0.0.1:3001",
            http_url="http://127.0.0.1:3000",
            verify_connection=fake_verify,
        )
        with self.assertRaises(PermissionError):
            await bridge.call_api("send_group_msg", {"group_id": 1, "message": []})
        self.assertEqual(calls, ["verify"])

    def test_structured_export_errors_csv_per_row_and_private_isolation(self):
        # Malformed .jsonl must NOT fall through to plain-text lines
        bad_jsonl = '{"user_id": 12345, "message": "你好"}\n{"user_id": 23456, "message": "半截'
        fmt, recs = parse_chat_log(bad_jsonl, filename="broken.jsonl")
        self.assertEqual(fmt, "jsonl")
        self.assertEqual(recs, [])

        # Mixed CSV with private + group_id=0 uses chat_id per row
        mixed_csv = (
            "message_type,group_id,chat_id,user_id,text\n"
            "private,0,c1,11111,你好呀\n"
            "private,0,c2,22222,无关私聊\n"
        )
        _, recs_csv = parse_chat_log(mixed_csv, filename="mixed.csv")
        self.assertEqual(extract_pairs(recs_csv), [])

        # Private JSON without self_id respects explicit chat_id and distinct participants
        pm_explicit = json.dumps(
            [
                {"message_type": "private", "target_id": 99999, "user_id": 11111, "chat_id": "a", "message": "你好啊"},
                {"message_type": "private", "target_id": 99999, "user_id": 22222, "chat_id": "b", "message": "无关回复"},
            ]
        )
        _, recs_pm = parse_chat_log(pm_explicit, filename="pm.json")
        self.assertEqual(extract_pairs(recs_pm), [])

        # Distinct self_id accounts with overlapping target_id must stay separate
        pm_two_accts = json.dumps(
            [
                {"message_type": "private", "target_id": 55555, "self_id": 11111, "user_id": 55555, "message": "你好啊"},
                {"message_type": "private", "target_id": 55555, "self_id": 22222, "user_id": 22222, "message": "无关消息"},
            ]
        )
        _, recs_two = parse_chat_log(pm_two_accts, filename="pm2.json")
        self.assertEqual(extract_pairs(recs_two), [])

    async def test_group_at_punctuation_trigger_hits_exact_corpus(self):
        self.bind()
        self.panel.import_corpus("p.txt", "lines", [("？？？", "别问，问就是玄学", "老王", 0)])
        # Sandbox simulator uses the same retrieval normalization
        sim = self.post(
            self.path + "simulate",
            {"message": "阿橘 ？？？", "scope": "0", "direct": True, "use_model": False},
        )
        self.assertEqual(sim.status_code, 200)
        self.assertEqual(sim.json["action"]["bubbles"], ["别问，问就是玄学"])

        # Even without space between @bot and punctuation, separator is preserved and exact trigger matches
        self.binding.handle_event(
            ob_msg(
                [{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": "？？？"}}],
                private=False,
                uid=20002,
                gid=20001,
                mid="g_at_punct",
            )
        )
        await asyncio.gather(*self.bot.jobs)
        self.assertEqual(self.send.await_args.args[3], "别问，问就是玄学")

        # A later simulation in another scope observes the same bot-wide cooldown.
        cooled = self.post(self.path + "simulate", {"message": "阿橘 ？？？", "use_model": False})
        self.assertEqual(cooled.json["retrieval_meta"]["cooldown_filtered"], 1)
        self.assertFalse(cooled.json["corpus_hits"])
        self.assertEqual(self.panel.get_usage_map()[digest("别问，问就是玄学")]["use_count"], 1)

    async def test_deleted_bot_account_guard_event_self_id_and_http_revalidation(self):
        # Deleting a bot retains account association so reusing the bot_id for another QQ is rejected
        self.assertEqual(self.post(self.path + "delete", {}).status_code, 200)
        r_reuse = self.post(
            "/connect",
            {
                "bot_id": BOT_ID,
                "name": "新号",
                "mode": "ws_client",
                "ws_url": "ws://127.0.0.1:3001",
                "self_id": "77777",
            },
        )
        self.assertEqual(r_reuse.status_code, 400)

        # Conflicting self_id on incoming event is rejected before reaching bot
        self.bot.owner = "10001"
        self.bot.self_id = "99999"
        self.send.reset_mock()
        self.binding.handle_event(ob_msg("你好", private=True, uid=10001, mid="wrong_self", self_id=88888))
        self.assertFalse(self.bot.jobs)

        # HTTP fallback revalidates identity on every account-sensitive call (not cached forever)
        verify_calls = 0

        async def alternating_verify(probe):
            nonlocal verify_calls
            verify_calls += 1
            return verify_calls == 1

        bridge = OneBotBridge(
            "ws_client",
            "ws://127.0.0.1:3001",
            http_url="http://127.0.0.1:3000",
            verify_connection=alternating_verify,
        )
        bridge._call_http = AsyncMock(return_value={"message_id": 1})
        self.assertEqual(await bridge.call_api("send_group_msg", {"group_id": 1}), {"message_id": 1})
        with self.assertRaises(PermissionError):
            await bridge.call_api("send_group_msg", {"group_id": 1})
        self.assertEqual(verify_calls, 2)

    def test_omitted_base_url_new_key_csv_private_and_paren_speaker(self):
        # Supplying a new api_key while omitting base_url entirely must be rejected
        self.reg.save_api_config("https://old.example/v1", "sk-old-key", "old-model", "")
        r = self.post("/api-config/test", {"api_key": "sk-new-key-only"})
        self.assertEqual(r.status_code, 400)

        # Two accounts sharing explicit private chat_id=55555 must stay separated
        same_cid = json.dumps(
            [
                {"message_type": "private", "self_id": 11111, "user_id": 55555, "chat_id": "55555", "message": "账号1消息"},
                {"message_type": "private", "self_id": 22222, "user_id": 55555, "chat_id": "55555", "message": "账号2消息"},
            ]
        )
        _, recs = parse_chat_log(same_cid, filename="same_cid.json")
        self.assertEqual(extract_pairs(recs), [])

        # Two-way private CSV with self_id/target_id pairs properly
        csv_pm = (
            "message_type,self_id,user_id,target_id,speaker,text\n"
            "private,11111,22222,11111,好友,晚饭吃啥\n"
            "private,11111,11111,22222,我,吃拉面\n"
        )
        _, recs_pm = parse_chat_log(csv_pm, filename="pm.csv")
        self.assertEqual(len(extract_pairs(recs_pm)), 1)

        # Speaker name containing parentheses without user_id must not fabricate a user_id in preview
        csv_paren = "speaker,text\n甲,你好呀\n乙 (某群),收到啦\n"
        prev = self.post(
            self.path + "import/preview",
            {"content": csv_paren, "filename": "paren.csv"},
        )
        self.assertEqual(prev.status_code, 200)
        sp_map = {s["name"]: s["user_id"] for s in prev.json["speakers"]}
        self.assertIn("乙 (某群)", sp_map)
        self.assertEqual(sp_map["乙 (某群)"], "")

    def test_solo_speaker_import_never_fabricates_triggers_and_same_uid_rename(self):
        # Same QQ user changing nickname across turns must NEVER pair their own messages as trigger->reply
        renamed_solo = json.dumps(
            [
                {"group_id": 100, "user_id": 2000012345, "time": 10, "sender": {"nickname": "旧昵称"}, "message": "第一句发言"},
                {"group_id": 100, "user_id": 2000012345, "time": 200, "sender": {"nickname": "新昵称"}, "message": "第二句发言"},
            ]
        )
        _, recs = parse_chat_log(renamed_solo, filename="solo.json")
        self.assertTrue(is_solo_speaker_records(recs))
        self.assertEqual(extract_pairs(recs), [])

        entries, stats = extract_solo_entries_with_stats(recs, target_speakers="qq:2000012345")
        self.assertEqual(stats["kept_count"], 2)
        self.assertTrue(all(trig == "" for trig, _, _, _ in entries))

        # Import solo entries into isolated panel and verify exact/lexical retrieval + dedup across batches
        demo_panel = self.reg.panel("demo")
        demo_panel.import_corpus("g1.jsonl", "jsonl", entries, target_speaker="qq:2000012345")
        demo_panel.import_corpus("g2.jsonl", "jsonl", entries, target_speaker="qq:2000012345")
        hits = demo_panel.search_corpus("第一句发言", top_k=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["trigger"], "")
        self.assertEqual(hits[0]["reply"], "第一句发言")
        # Duplicate reply across two batches should only occupy one slot in top-k output
        self.assertEqual(sum(1 for h in hits if h["reply"] == "第一句发言"), 1)

    async def test_group_auto_collect_target_account_excludes_images_and_self_triggers(self):
        self.bind()
        self.panel.seen("20001", "自动收集测试群")

        # Invalid QQ in auto_collect.targets must be rejected
        st_bad = self.get(self.path + "state").json
        st_bad["state"]["auto_collect"] = {"enabled": True, "targets": ["not_a_qq"]}
        self.assertEqual(
            self.post(self.path + "save", {"rev": st_bad["rev"], "state": st_bad["state"]}).status_code,
            400,
        )

        # Enable auto-collect for target QQ 2000012345
        st = self.get(self.path + "state").json
        st["state"]["auto_collect"] = {"enabled": True, "targets": ["2000012345"]}
        self.assertEqual(
            self.post(self.path + "save", {"rev": st["rev"], "state": st["state"]}).status_code,
            200,
        )

        # 1) Pure image and mixed text+image messages from target account must NOT be collected
        self.binding.handle_event(
            ob_msg(
                [{"type": "image", "data": {"url": "https://gchat.qpic.cn/test.png"}}],
                private=False,
                uid=2000012345,
                gid=20001,
                mid="ac_img1",
            )
        )
        self.binding.handle_event(
            ob_msg(
                [
                    {"type": "text", "data": {"text": "图文混排不要入库"}},
                    {"type": "image", "data": {"url": "https://gchat.qpic.cn/test2.png"}},
                ],
                private=False,
                uid=2000012345,
                gid=20001,
                mid="ac_img2",
            )
        )

        # 2) Non-target account speaks, then target account replies with plain text -> collected with trigger
        self.binding.handle_event(
            ob_msg("今晚补哪道题", private=False, uid=20002, gid=20001, mid="ac_other1")
        )
        self.binding.handle_event(
            ob_msg("先把签到题过了再说", private=False, uid=2000012345, gid=20001, mid="ac_ok1")
        )

        # 3) Target account speaks again immediately -> collected standalone with empty trigger (NOT own prev msg)
        self.binding.handle_event(
            ob_msg("顺便把模板也整理一下", private=False, uid=2000012345, gid=20001, mid="ac_ok2")
        )

        # 4) Duplicate utterance should be deduplicated
        self.binding.handle_event(
            ob_msg("顺便把模板也整理一下", private=False, uid=2000012345, gid=20001, mid="ac_dup")
        )

        # Wait for background auto-collect tasks to finish
        if self.bot.bg_jobs:
            await asyncio.gather(*list(self.bot.bg_jobs))

        with self.panel.db() as db:
            rows = db.execute(
                "SELECT trigger_text, reply_text, speaker FROM corpus ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], ("今晚补哪道题", "先把签到题过了再说", "2000012345"))
        self.assertEqual(rows[1], ("", "顺便把模板也整理一下", "2000012345"))
        # Immediately searchable via inverted index
        hits = self.panel.search_corpus("模板整理", top_k=3)
        self.assertTrue(hits and hits[0]["reply"] == "顺便把模板也整理一下")


    @staticmethod
    def model_response(obj):
        content = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        return NS(choices=[NS(message=NS(content=content))])

    @staticmethod
    def tool_response(name="reply_with_corpus", **args):
        call = NS(type="function", function=NS(name=name, arguments=json.dumps(args)))
        return NS(choices=[NS(message=NS(content=None, tool_calls=[call]))])

    def fake_model(self):
        card = self.model_response(dict(
            intents=["安慰"], emotions=["共情"], topics=["考试"],
            synthetic_triggers=["模拟测验又挂科", "期末考砸了"],
        ))
        return NS(
            chat=NS(completions=NS(create=AsyncMock(return_value=card))),
            embeddings=NS(create=AsyncMock(return_value=NS(data=[NS(embedding=[3, 4])]))),
            close=AsyncMock(),
        )

    def configure_models(self):
        return self.reg.save_api_config("https://model.invalid/v1", "secret", "chat", "", "vec")

    async def test_rrf_and_model_scoped_vector_recall(self):
        self.assertAlmostEqual(rrf([(1, [3, 1]), (0.9, [1, 2])])[1], 1 / 62 + 0.9 / 61)
        self.panel.import_corpus("vec", "txt", [
            ("今天天气", "雨停了", "甲", 0), ("", "出门记得带伞", "乙", 0),
            ("", "别的模型", "丙", 0), ("", "其他维度", "丁", 0),
        ])
        self.panel.save_vector(1, "vec", unit_vector([4, -3]))
        self.panel.save_vector(2, "vec", unit_vector([30, 40]))
        self.panel.save_vector(3, "other", unit_vector([3, 4]))
        self.panel.save_vector(4, "vec", unit_vector([3, 4, 5]))
        client = self.fake_model()
        meta = {}
        hits = await hybrid_recall(self.panel, "适合骑车吗", client=client, embedding_model="vec", meta=meta)
        self.assertEqual(hits[0]["reply"], "出门记得带伞")
        self.assertEqual(meta["routes"]["vector"], 2)
        self.assertAlmostEqual(hits[0]["cosine"], 1.0, places=5)
        self.assertEqual(client.embeddings.create.await_count, 1)
        with patch("retrieval.np", None):
            ranked = vector_top(self.panel, "vec", unit_vector([3, 4]))
            self.assertEqual([cid for cid, _ in ranked], [2, 1])
            self.assertAlmostEqual(ranked[0][1], 1.0, places=5)
        await hybrid_recall(self.panel, "今天天气", client=client, embedding_model="missing")
        self.assertEqual(client.embeddings.create.await_count, 1)
        client.embeddings.create.side_effect = TimeoutError
        hits = await hybrid_recall(self.panel, "今天天气", client=client, embedding_model="vec", meta=meta)
        self.assertEqual(meta["vector_error"], "TimeoutError")
        self.assertEqual(hits[0]["reply"], "雨停了")
        with self.assertRaises(ValueError):
            unit_vector([0, 0])

    async def test_doc2query_card_index_and_delete(self):
        batch = self.panel.import_corpus("card", "txt", [("", "天亮再出发", "甲", 0)])
        self.assertFalse(self.panel.search_corpus("模拟测验又挂科"))
        client = self.fake_model()
        await enrich_corpus(self.panel, client, {"chat_model": "chat", "embedding_model": "vec"},
                            do_cards=True, do_vectors=True)
        for query in ("模拟测验又挂科", "共情", "安慰", "考试"):
            hit = self.panel.search_corpus(query)[0]
            self.assertEqual(hit["reply"], "天亮再出发")
            self.assertEqual(hit["trigger"], "")
        sim = self.post(self.path + "simulate", {"message": "模拟测验又挂科", "use_model": False})
        self.assertEqual(sim.json["action"]["bubbles"], ["天亮再出发"])
        self.assertEqual(sim.json["retrieval_meta"]["routes"]["lexical"], 1)
        self.assertTrue(self.panel.delete_batch(batch))
        self.panel.save_vector(1, "vec", unit_vector([1, 0]))
        self.panel.save_card(1, hit)
        with self.panel.db() as db:
            for table in ("corpus", "corpus_terms", "corpus_cards", "corpus_vectors"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_bot_wide_usage_frequency_cooldown_mmr_and_sampling(self):
        now = 200000
        self.panel.record_corpus_usage("A", "旧话", now - COOLDOWN - 1)
        self.panel.record_corpus_usage("B", "旧话", now - COOLDOWN)
        self.panel.record_corpus_usage("A", "冷却中", now - COOLDOWN + 1)
        usage = self.reg.panel(BOT_ID).get_usage_map("C")
        self.assertEqual(usage[digest("旧话")]["use_count"], 2)
        self.assertFalse(self.reg.panel("demo").get_usage_map("A"))
        candidates = [dict(reply=s, score=v) for s, v in [
            ("冷却中", 10), ("旧话", 1), ("现在开始愉快摸鱼", 1), ("现在开始愉快摸鱼啊", 0.99),
            ("换个角度想一想", 0.87), ("换个角度想一想", 0.8),
        ]]
        meta = {}
        ranked = diversify_candidates(candidates, usage, now=now, meta=meta)
        self.assertEqual(meta["cooldown_filtered"], 1)
        self.assertEqual(len(ranked), 4)
        self.assertEqual([h["reply"] for h in ranked[:2]], ["现在开始愉快摸鱼", "换个角度想一想"])
        self.assertAlmostEqual(next(h["score"] for h in ranked if h["reply"] == "旧话"), 1 / 2.3)
        self.assertFalse(diversify_candidates(candidates[:1], usage, now=now))
        with patch("retrieval.random.choices", side_effect=lambda pool, **kw: [pool[-1]]) as choose:
            picked = sample_local(ranked, True)
            self.assertNotEqual(picked, ranked[0])
            self.assertEqual(len(choose.call_args.args[0]), 3)

    def test_three_hour_cooldown_boundary_at_send(self):
        self.assertEqual(COOLDOWN, 3 * 3600)
        self.panel.record_corpus_usage("A", "三小时前", 200000 - 10800)
        self.panel.record_corpus_usage("B", "差一秒", 200000 - 10799)
        with patch("panel_store.time.time", return_value=200000):
            self.assertFalse(self.panel.reply_cooling("三小时前"))
            self.assertTrue(self.panel.reply_cooling("差一秒"))
        usage = self.panel.get_usage_map("C")
        hits = [dict(reply="开头", score=1, burst=["开头", "差一秒"])]
        self.assertEqual(diversify_candidates(hits, usage, now=200000)[0]["burst"], [])
        self.assertEqual(diversify_candidates(hits, usage, now=200001)[0]["burst"], hits[0]["burst"])

    async def test_short_context_and_200_candidates_reach_model_and_respect_rejection(self):
        self.configure_models()
        self.panel.import_corpus("大语料", "txt", [
            ("", f"排位开黑第{i}局，马上来", "甲", 0) for i in range(330)
        ])
        for i in range(210):
            self.store.add(f"m{i}", "A", "甲", f"聊天{i}")
        self.store.add("other", "B", "乙", "另一群")
        self.store.add("now", "A", "甲", "今晚排位开黑吗")
        self.store.add("later", "A", "甲", "后来的消息")
        rows = self.store.recent("A", ("now", self.store.parent("A", "m0")), through="now", group=True)
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[0][0], "m0")
        self.assertEqual(rows[-1][2], "[回复 m1] 今晚排位开黑吗")
        self.assertTrue(all(r[0] not in {"other", "later"} for r in rows))
        fake = self.fake_model()
        create = fake.chat.completions.create
        create.side_effect = [
            self.model_response({"queries": ["排位开黑", "马上来"], "mood": "轻松", "reply_intent": "答应对方，等我一会儿"}),
            self.tool_response(ids=["c200", "c001"]), self.model_response({"verdict": "reject"}),
            self.tool_response("stay_silent"),
        ]
        with patch("engine.make_openai_client", return_value=fake):
            eng = Engine("阿橘", self.reg.get_api_config)
            cfg = self.panel.snapshot("A")
            hits, meta = await search_corpus_for_rows(self.panel, rows, eng, True, cfg, "A")
            self.assertEqual((meta["context_count"], meta["candidate_count"]), (16, 200))
            for _ in range(2):
                act = await eng.decide(rows, True, config=cfg, corpus_hits=hits)
                self.assertEqual(act, {"action": "silent", "via": "model"})
            await eng.close()
        payloads = [json.loads(call.kwargs["messages"][1]["content"]) for call in create.await_args_list]
        self.assertEqual([len(obj["messages"]) for obj in payloads], [6, 16, 5, 16])
        self.assertNotIn("corpus", payloads[0])
        self.assertEqual(payloads[1]["task_hint"]["reply_intent"], "答应对方，等我一会儿")
        self.assertEqual(payloads[2]["task_hint"], payloads[1]["task_hint"])
        schema = create.await_args_list[1].kwargs["tools"][0]["function"]
        self.assertEqual(schema["name"], "reply_with_corpus")
        ids = schema["parameters"]["properties"]["ids"]
        self.assertEqual((ids["minItems"], ids["maxItems"]), (2, 5))
        self.assertEqual(ids["items"]["enum"], list(payloads[1]["corpus"]))
        self.assertEqual(len(payloads[1]["corpus"]), 200)
        self.assertEqual(payloads[1]["corpus"]["c200"], {"say": hits[199]["reply"]})
        self.assertEqual(payloads[2]["draft"], [hits[199]["reply"], hits[0]["reply"]])

    def test_simulation_keeps_twelve_prior_turns(self):
        self.configure_models()
        fake = self.fake_model()
        fake.chat.completions.create.return_value = self.tool_response("stay_silent")
        with patch("engine.make_openai_client", return_value=fake):
            res = self.post(self.path + "simulate", {
                "message": "当前", "history": [["甲", str(i)] for i in range(250)],
            })
        self.assertEqual(res.json["retrieval_meta"]["context_count"], 13)
        payload = json.loads(fake.chat.completions.create.await_args.kwargs["messages"][1]["content"])
        self.assertEqual(payload["messages"][0], ["甲", "238"])
        self.assertEqual(payload["messages"][-1][1], "当前")

    async def test_live_usage_across_groups_and_simulation_isolation(self):
        self.panel.import_corpus("r", "txt", [
            ("查岗", "我在线", "甲", 0), ("查岗", "刚上线", "乙", 0), ("查岗", "刚上线", "丙", 0),
        ])
        async def turn(chat):
            room = self.bot.rooms[chat]
            room.direct, room.generation, room.through = True, 1, "q" + chat
            self.store.add(room.through, chat, "甲", "查岗")
            await self.bot.respond("group", chat, chat, room, 1, 0)
        self.send.side_effect = ["one", "two"]
        await turn("10001")
        first = self.send.await_args.args[3]
        sim = self.post(self.path + "simulate", {"message": "查岗", "scope": "10002", "use_model": False})
        self.assertEqual(sim.json["retrieval_meta"]["cooldown_filtered"], 1)
        self.assertNotEqual(sim.json["action"]["bubbles"], [first])
        self.assertEqual(len(self.panel.get_usage_map("10002")), 1)
        await turn("10002")
        self.assertNotEqual(self.send.await_args.args[3], first)
        self.assertEqual(len(self.panel.get_usage_map("10003")), 2)
        self.assertFalse(self.post(self.path + "simulate", {"message": "查岗", "use_model": False}).json["corpus_hits"])
        self.panel.import_corpus("failure", "txt", [("查岗", "未送达", "甲", 0)])
        self.send.side_effect = RuntimeError("mock failure")
        await turn("10003")
        self.assertNotIn(digest("未送达"), self.panel.get_usage_map())

    async def test_concurrent_rooms_reserve_one_reply_until_sent(self):
        self.panel.import_corpus("race", "txt", [("查岗", "我在线", "甲", 0)])
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_for_delivery(*args):
            entered.set()
            await release.wait()
            return "sent"

        async def turn(chat):
            room = self.bot.rooms[chat]
            room.direct, room.generation, room.through = True, 1, "q" + chat
            self.store.add(room.through, chat, "甲", "查岗")
            await self.bot.respond("group", chat, chat, room, 1, 0)

        self.send.side_effect = wait_for_delivery
        first = asyncio.create_task(turn("10001"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(turn("10002"), 3)
            self.assertFalse(self.panel.get_usage_map())
            self.assertEqual(self.send.await_count, 1)
        finally:
            release.set()
            await first
        self.assertEqual(self.panel.get_usage_map()[digest("我在线")]["use_count"], 1)
        self.assertFalse(self.bot.pending_replies)

    async def test_plan_strict_fallback_and_semantic_reranking(self):
        self.configure_models()
        plan = {"queries": ["模拟测验又挂科", "考试失利"], "mood": "共情"}
        client = self.fake_model()
        eng = Engine("合成", self.reg.get_api_config)
        rows = [("id", "甲", "难受")]
        with patch("engine.make_openai_client", return_value=client):
            create = client.chat.completions.create
            self.assertEqual((await eng.plan_retrieval(rows, True, {"has_corpus": False}))["queries"], [])
            create.assert_not_awaited()
            create.side_effect = [self.model_response(obj) for obj in (
                plan, "bad", "前缀" + json.dumps(plan), {"queries": ["x", 3], "mood": "接梗"},
            )] + [TimeoutError()]
            self.assertEqual(await eng.plan_retrieval(rows, True, {}), plan)
            self.assertEqual(create.await_args.kwargs["max_tokens"], 420)
            for _ in range(4):
                self.assertEqual(await eng.plan_retrieval(rows, True, {}), {"queries": [], "mood": ""})
            await eng.close()
            self.panel.import_corpus("card", "txt", [("", "天亮再出发", "甲", 0)])
            self.panel.save_card(1, dict(intents=[], emotions=["安慰"], topics=["学业"],
                                         synthetic_triggers=["模拟测验又挂科"]))
            self.panel.import_corpus("second", "txt", [("难受", "陪你一起去", "甲", 0)])
            create.side_effect = [self.model_response(plan),
                                  self.tool_response(ids=["c001", "c002"]),
                                  self.model_response({"verdict": "keep"})]
            res = self.post(self.path + "simulate", {"message": "难受"})
            self.assertEqual(res.json["retrieval_meta"]["queries"], plan["queries"])
            self.assertEqual(res.json["action"]["source"], "corpus")
            payload = json.loads(create.await_args_list[-2].kwargs["messages"][1]["content"])
            self.assertIn(dict(say="天亮再出发"), payload["corpus"].values())
            self.assertFalse(self.panel.get_usage_map())

    def wait_enrichment(self, path):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            status = self.get(path).json
            if not status["running"]:
                return status
            time.sleep(0.01)
        self.fail("enrichment job failed to finish")

    def test_auto_cards_new_live_and_imported_only_with_persistent_opt_in(self):
        path = self.path + "corpus/enrich"
        tick = self.client.application.extensions["auto_card_tick"]
        self.configure_models()
        self.panel.import_corpus("old", "txt", [
            ("", "已有标签", "甲", 0), ("", "未授权的历史内容", "甲", 0),
        ])
        old = dict(intents=["旧意图"], emotions=["平静"], topics=["随便"], synthetic_triggers=["旧前文"])
        self.panel.save_card(1, old)
        fake = self.fake_model()
        with patch("engine.make_openai_client", return_value=fake) as make:
            self.assertFalse(self.get(path).json["auto_cards"])
            self.assertEqual(self.post("/b/demo/corpus/enrich/auto", {"enabled": True}).status_code, 403)
            self.assertEqual(self.post(path + "/auto", {"enabled": 1}).status_code, 400)
            tick()
            make.assert_not_called()
            self.assertTrue(self.post(path + "/auto", {"enabled": True}).json["auto_cards"])
            self.panel.collect_live_utterance("42", "小群", "什么事", "没关系", "123456")
            self.panel.apply_import_atomic("import", "txt", [("", "一起去吧", "甲", 0)], [])
            self.post(path + "/auto", {"enabled": True})
            self.assertEqual(self.reg.get(BOT_ID)["auto_cards_after"], 2)
            tick()
            self.assertEqual(self.wait_enrichment(path)["cards_done"], 2)
            # Recreate the manager with the same database, without starting real workers.
            reboot = create_app(Registry(self.reg.folder), self.workers, ORIGIN)
            reboot.extensions["auto_card_tick"]()
            deadline = time.monotonic() + 3
            while self.panel.enrichment_status()["cards_done"] < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.panel.enrichment_status()["cards_done"], 3)
            tick()
            calls = fake.chat.completions.create.await_args_list
            self.assertEqual([json.loads(c.kwargs["messages"][1]["content"]) for c in calls], [
                {"prev": "什么事", "say": "没关系"}, {"prev": "", "say": "一起去吧"},
            ])
            self.assertEqual(self.panel.corpus_items([1])[1]["intents"], ["旧意图"])
            fake.embeddings.create.assert_not_called()
            self.assertFalse(self.post(path + "/auto", {"enabled": False}).json["auto_cards"])
            self.panel.collect_live_utterance("42", "小群", "", "别标了", "123456")
            tick()
            self.assertEqual(make.call_count, 2)

    def test_auto_cards_retry_skip_unconfigured_and_pause(self):
        path = self.path + "corpus/enrich"
        tick = self.client.application.extensions["auto_card_tick"]
        self.post(path + "/auto", {"enabled": True})
        self.panel.import_corpus("new", "txt", [("", "甲甲", "a", 0), ("", "乙乙", "b", 0)])
        fake = self.fake_model()
        with patch("engine.make_openai_client", return_value=fake) as make:
            tick()
            make.assert_not_called()
            self.configure_models()
            with self.reg.db() as db:
                db.execute("UPDATE bots SET active=0")
            tick()
            make.assert_not_called()
            with self.reg.db() as db:
                db.execute("UPDATE bots SET active=1")
            fake.chat.completions.create.side_effect = TimeoutError("sensitive")
            tick()
            self.assertEqual(self.wait_enrichment(path)["last_error"], "TimeoutError")
            self.assertEqual(self.panel.next_auto_card(0), 2)
            fake.chat.completions.create.side_effect = None
            tick()
            self.assertEqual(self.wait_enrichment(path)["cards_done"], 1)
            self.assertIsNone(self.panel.next_auto_card(0))
            with self.panel.db() as db:
                db.execute("UPDATE card_retries SET retry_after=0")
            self.reg.save_api_config("https://model.invalid/v1", "", "new-chat", "", "")
            tick()
            self.assertEqual(self.wait_enrichment(path)["cards_done"], 2)
            self.assertEqual(fake.chat.completions.create.await_args.kwargs["model"], "new-chat")
            with self.panel.db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM card_retries").fetchone()[0], 0)

    def test_auto_cards_share_slot_and_can_cancel(self):
        self.configure_models()
        path = self.path + "corpus/enrich"
        self.post(path + "/auto", {"enabled": True})
        self.panel.import_corpus("new", "txt", [("", "一条新消息", "a", 0)])
        tick = self.client.application.extensions["auto_card_tick"]
        fake = self.fake_model()
        entered = threading.Event()
        async def block(**kwargs):
            entered.set()
            await asyncio.sleep(30)
        fake.chat.completions.create.side_effect = block
        with patch("engine.make_openai_client", return_value=fake) as make:
            tick()
            self.assertTrue(entered.wait(3))
            self.assertTrue(self.get(path).json["auto_running"])
            tick()
            self.assertEqual(self.post(path, {"do_cards": True}).status_code, 409)
            self.post(path + "/auto", {"enabled": False})
            self.assertEqual(self.wait_enrichment(path)["cards_done"], 0)
            tick()
            make.assert_called_once()

    def test_explicit_demo_enrichment_incremental_and_model_change(self):
        self.configure_models()
        panel = self.reg.panel("demo")
        batch = panel.import_corpus("a", "txt", [("", "甲", "a", 0), ("", "乙", "a", 0)])
        panel.import_corpus("b", "txt", [("", "丙", "a", 0)])
        path = "/b/demo/corpus/enrich"
        options = dict(do_cards=True, do_vectors=True, batch_id=batch, limit=1)
        client = self.fake_model()
        with patch("engine.make_openai_client", return_value=client) as make:
            self.assertEqual(self.get(path).json["total"], 3)
            for consent in (None, "true", 1, False):
                self.assertEqual(self.post(path, dict(options, allow_external_for_demo=consent)).status_code, 403)
            make.assert_not_called()
            options["allow_external_for_demo"] = True
            self.assertEqual(self.post(path, dict(options, limit=True)).status_code, 400)
            for expected in (1, 2, 2):
                self.assertEqual(self.post(path, options).status_code, 200)
                status = self.wait_enrichment(path)
                self.assertEqual(status["last_error"], "")
                self.assertEqual((status["cards_done"], status["vectors_done"]), (expected, expected))
            self.assertEqual(client.chat.completions.create.await_count, 2)
            self.assertEqual(client.embeddings.create.await_count, 2)
            self.reg.save_api_config("https://model.invalid/v1", "", "chat", "", "vec2")
            self.assertEqual(self.get(path).json["vectors_done"], 0)
            self.post(path, options)
            self.assertEqual(self.wait_enrichment(path)["vectors_done"], 1)
            self.assertEqual(client.chat.completions.create.await_count, 2)
            self.assertEqual(client.embeddings.create.await_args.kwargs["model"], "vec2")

    def test_enrichment_cancel_resume_and_error_redaction(self):
        self.configure_models()
        self.panel.import_corpus("a", "txt", [("", "甲", "a", 0), ("", "乙", "a", 0)])
        path = self.path + "corpus/enrich"
        client = self.fake_model()
        entered = threading.Event()
        async def block(**kwargs):
            entered.set()
            await asyncio.sleep(30)
        client.embeddings.create.side_effect = block
        options = dict(do_cards=True, do_vectors=True)
        with patch("engine.make_openai_client", return_value=client):
            self.assertEqual(self.post(path, options).status_code, 200)
            self.assertTrue(entered.wait(3))
            self.assertEqual(self.post(path, options).status_code, 409)
            self.assertEqual(self.post(path + "/stop", {}).status_code, 200)
            status = self.wait_enrichment(path)
            self.assertEqual((status["cards_done"], status["vectors_done"]), (1, 0))
            client.embeddings.create.side_effect = RuntimeError("private content")
            self.post(path, options)
            self.assertEqual(self.wait_enrichment(path)["last_error"], "RuntimeError")
            client.embeddings.create.side_effect = None
            self.post(path, options)
            status = self.wait_enrichment(path)
            self.assertEqual((status["cards_done"], status["vectors_done"]), (2, 2))
            self.assertEqual(client.chat.completions.create.await_count, 2)

    async def test_embedding_config_hot_reload_and_env(self):
        with patch.dict("os.environ", {"TUNER_EMBEDDING_MODEL": "env-vec"}):
            self.assertEqual(self.reg.get_api_config()["embedding_model"], "env-vec")
            self.assertEqual(_worker_env()["TUNER_EMBEDDING_MODEL"], "env-vec")
            cfg = dict(base_url="https://model.invalid/v1", api_key="secret", embedding_model="vec")
            pub = self.post("/api-config", cfg).json["api"]
            self.assertTrue(pub["embedding_ready"])
            self.assertFalse(pub["ready"])
            eng = Engine("test", self.reg.get_api_config)
            with patch("engine.make_openai_client", side_effect=lambda *a, **kw: self.fake_model()):
                self.assertEqual(eng.embedding_provider()[1], "vec")
                cfg["embedding_model"] = "new"
                self.post("/api-config", cfg)
                self.assertEqual(eng.embedding_provider()[1], "new")
                cfg["embedding_model"] = ""
                self.assertFalse(self.post("/api-config", cfg).json["api"]["embedding_ready"])
                self.assertEqual(eng.embedding_provider(), (None, ""))
                await eng.close()

    async def test_reviewer_fixes_echo_cooldown_media_uid_and_error_redaction(self):
        self.bind()
        self.panel.seen("20001", "群A")
        self.panel.seen("20002", "群B")

        # 1) API test error must NOT echo raw exception string (could contain Bearer secret)
        async def leaky_tester(base_url, api_key, model):
            raise RuntimeError(f"401 Unauthorized: invalid token Bearer {api_key}")

        c_leak = create_app(self.reg, self.workers, ORIGIN, api_tester=leaky_tester).test_client()
        lk = self.reg.login_link()
        c_leak.post("/login", json={"key": lk}, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Tuner": "1"})
        r_err = c_leak.post(
            "/api-config/test",
            json={"base_url": "https://api.example/v1", "api_key": "sk-secret-do-not-leak", "chat_model": "m"},
            base_url=ORIGIN,
            headers={"Origin": ORIGIN, "X-Tuner": "1"},
        )
        self.assertEqual(r_err.status_code, 502)
        self.assertNotIn("sk-secret-do-not-leak", r_err.text)

        # 2) Auto-collect excludes share cards, pure face, .uk URLs, and skips missing-UID legacy messages as triggers
        st = self.get(self.path + "state").json
        st["state"]["auto_collect"] = {"enabled": True, "targets": ["2000012345"]}
        self.assertEqual(self.post(self.path + "save", {"rev": st["rev"], "state": st["state"]}).status_code, 200)

        self.store.add("legacy_no_uid", "20001", "某人", "旧库无UID发言", uid="")
        self.binding.handle_event(ob_msg([{"type": "face", "data": {"id": "14"}}], private=False, uid=2000012345, gid=20001, mid="m_face"))
        self.binding.handle_event(ob_msg([{"type": "text", "data": {"text": "看链接 example.uk/test"}}], private=False, uid=2000012345, gid=20001, mid="m_uk"))
        self.binding.handle_event(
            ob_msg(
                [{"type": "text", "data": {"text": "混合分享"}}, {"type": "share", "data": {"url": "https://a.com"}}],
                private=False,
                uid=2000012345,
                gid=20001,
                mid="m_share",
            )
        )
        # Current-turn message collected by auto_collect must NOT be echoed back verbatim in the same turn
        self.send.reset_mock()
        self.binding.handle_event(
            ob_msg(
                [{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": " 今天吃什么呢"}}],
                private=False,
                uid=2000012345,
                gid=20001,
                mid="m_echo_check",
            )
        )
        if self.bot.bg_jobs:
            await asyncio.gather(*list(self.bot.bg_jobs))
        await asyncio.gather(*self.bot.jobs)
        with self.panel.db() as db:
            rows = db.execute("SELECT trigger_text, reply_text FROM corpus ORDER BY id").fetchall()
        # Only "今天吃什么呢" was collected, with empty trigger (legacy_no_uid ignored), and bot did NOT echo it back
        self.assertEqual(rows, [("", "今天吃什么呢")])
        if self.send.await_args:
            self.assertNotEqual(self.send.await_args.args[3], "今天吃什么呢")

        # 3) Same embedding model name across different provider origins gets distinct vector keys
        from retrieval import vector_model_key

        self.assertNotEqual(
            vector_model_key("https://provider-a.example/v1", "embedding"),
            vector_model_key("https://provider-b.example/v1", "embedding"),
        )

    async def test_napcat_webui_qr_endpoints_and_observe_mode_auto_collect(self):
        from napcat_webui import render_qr_data_uri

        # 1) QR data URI rendering & strict data-URI allowlist
        uri = render_qr_data_uri("https://txz.qq.com/p?k=test123")
        self.assertTrue(uri.startswith("data:image/svg+xml;base64,"))
        self.assertEqual(render_qr_data_uri("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="), "")
        self.assertEqual(render_qr_data_uri("data:image/png;base64,QUFB"), "data:image/png;base64,QUFB")

        # 2) NapCat WebUI endpoints + origin-change token guard
        class FakeNapCat:
            def __init__(self):
                self.refreshed = 0
                self.quick = []

            async def probe_status(self, **kw):
                return {
                    "configured": bool(kw.get("webui_url")),
                    "has_webui": bool(kw.get("webui_url")),
                    "state": "waiting_qr" if kw.get("webui_url") else "unconfigured",
                    "online": False,
                    "uin": "",
                    "nickname": "",
                    "onebot_ok": False,
                    "webui_ok": bool(kw.get("webui_url")),
                    "qrcode_data_uri": uri if kw.get("webui_url") else "",
                    "has_qrcode": bool(kw.get("webui_url")),
                    "login_error": "",
                    "quick_accounts": [{"uin": "12345678", "nickName": "小号"}],
                    "checked_at": 1.0,
                    "errors": [],
                }

            async def refresh_qrcode(self, **kw):
                self.refreshed += 1
                return await self.probe_status(**kw)

            async def quick_login(self, **kw):
                self.quick.append(kw.get("uin"))
                return {"ok": True, "uin": kw.get("uin")}

        fake_nc = FakeNapCat()
        c_nc = create_app(self.reg, self.workers, ORIGIN, napcat_client=fake_nc).test_client()
        lk = self.reg.login_link()
        c_nc.post("/login", json={"key": lk}, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Tuner": "1"})

        hdr = {"Origin": ORIGIN, "X-Tuner": "1"}
        r_cfg = c_nc.post(
            f"/b/{BOT_ID}/napcat/config",
            json={"webui_url": "http://127.0.0.1:6199", "webui_token": "tok-secret-1"},
            base_url=ORIGIN,
            headers=hdr,
        )
        self.assertEqual(r_cfg.status_code, 200)
        self.assertTrue(r_cfg.json["has_webui_token"])

        # Origin change without new token must be rejected
        r_cross = c_nc.post(
            f"/b/{BOT_ID}/napcat/config",
            json={"webui_url": "http://127.0.0.1:6200"},
            base_url=ORIGIN,
            headers=hdr,
        )
        self.assertEqual(r_cross.status_code, 400)

        r_st = c_nc.get(f"/b/{BOT_ID}/napcat/status", base_url=ORIGIN)
        self.assertEqual(r_st.status_code, 200)
        self.assertEqual(r_st.json["state"], "waiting_qr")
        self.assertTrue(r_st.json["has_qrcode"])

        r_ref = c_nc.post(f"/b/{BOT_ID}/napcat/refresh-qr", json={}, base_url=ORIGIN, headers=hdr)
        self.assertEqual(r_ref.status_code, 200)
        self.assertEqual(fake_nc.refreshed, 1)

        r_ql = c_nc.post(
            f"/b/{BOT_ID}/napcat/quick-login", json={"uin": "12345678"}, base_url=ORIGIN, headers=hdr
        )
        self.assertEqual(r_ql.status_code, 200)
        self.assertEqual(fake_nc.quick, ["12345678"])

        # 3) Observe mode (live_reply=False) without owner bound:
        #    discovers group, runs auto_collect, but sends ZERO real group replies
        self.bot.owner = None
        st = self.get(self.path + "state").json
        st["state"]["live_reply"] = False
        st["state"]["auto_collect"] = {"enabled": True, "targets": ["2000012345"]}
        self.assertEqual(self.post(self.path + "save", {"rev": st["rev"], "state": st["state"]}).status_code, 200)

        self.send.reset_mock()
        self.binding.handle_event(ob_msg("晚上打排位吗", private=False, uid=20002, gid=30001, mid="obs_other"))
        self.binding.handle_event(
            ob_msg(
                [{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": " 等我吃完饭就上号"}}],
                private=False,
                uid=2000012345,
                gid=30001,
                mid="obs_target",
            )
        )
        if self.bot.bg_jobs:
            await asyncio.gather(*list(self.bot.bg_jobs))
        if self.bot.jobs:
            await asyncio.gather(*list(self.bot.jobs))
        self.assertFalse(self.send.called)
        with self.panel.db() as db:
            collected = db.execute("SELECT trigger_text, reply_text FROM corpus").fetchall()
            rooms = dict(db.execute("SELECT chat, name FROM rooms").fetchall())
        self.assertIn("30001", rooms)
        self.assertEqual(collected, [("晚上打排位吗", "等我吃完饭就上号")])

    async def test_fenced_plan_retrieval_and_solo_echo_penalty(self):
        self.panel.import_corpus(
            "solo",
            "txt",
            [
                ("", "介绍一下自己", "甲", 0),
                ("", "禁止复读", "甲", 0),
                ("", "懒得自我介绍，自己翻群记录", "甲", 0),
            ],
        )
        self.configure_models()
        fenced = '```json\n{"queries": ["懒得 自我介绍 翻群记录", "神秘 自己看 别问"], "mood": "调侃"}\n```'
        fake = NS(
            chat=NS(completions=NS(create=AsyncMock(return_value=self.model_response(fenced)))),
            embeddings=NS(create=AsyncMock()),
            close=AsyncMock(),
        )
        with patch("engine.make_openai_client", return_value=fake):
            eng = Engine("测试机器人", self.reg.get_api_config)
            try:
                hits, meta = await search_corpus_for_rows(
                    self.panel,
                    [("m1", "群友甲", "能不能介绍一下你自己")],
                    eng,
                    True,
                    self.panel.snapshot("0"),
                    "0",
                )
            finally:
                await eng.close()
        self.assertEqual(meta["mood"], "调侃")
        self.assertEqual(len(meta["queries"]), 2)
        self.assertEqual(hits[0]["reply"], "懒得自我介绍，自己翻群记录")

    async def test_model_burst_quotes_first_and_cools_every_sent_message(self):
        self.bind()
        self.panel.import_corpus(
            "combo",
            "txt",
            [
                ("今晚开黑吗", "先等等我吃完饭", "甲", 0),
                ("", "大概十分钟上线", "甲", 0),
                ("", "别又把我卖了就行", "甲", 0),
            ],
        )
        lines = ["先等等我吃完饭", "大概十分钟上线", "别又把我卖了就行"]
        self.configure_models()
        self.bot.engine.api_provider = self.reg.get_api_config
        plan_resp = self.model_response({"queries": ["吃饭 上线 开黑", "十分钟 卖了"], "mood": "调侃"})
        def answer(**kwargs):
            if "tools" in kwargs:
                pool = json.loads(kwargs["messages"][1]["content"])["corpus"]
                by_text = {v["say"]: k for k, v in pool.items()}
                return self.tool_response(ids=[by_text[t] for t in lines])
            return self.model_response({"verdict": "keep"}) if "response_format" in kwargs else plan_resp
        self.send.side_effect = ["out1", "out2", "out3"]
        fake = NS(
            chat=NS(completions=NS(create=AsyncMock(side_effect=answer))),
            embeddings=NS(create=AsyncMock()),
            close=AsyncMock(),
        )
        with patch("engine.make_openai_client", return_value=fake), patch("bot.asyncio.sleep", new=AsyncMock()):
            self.send.reset_mock()
            self.binding.handle_event(
                ob_msg([{"type": "at", "data": {"qq": "99999"}}, {"type": "text", "data": {"text": " 今晚开黑吗"}}], private=False, uid=20002, gid=20001, mid="m_combo1")
            )
            await asyncio.gather(*self.bot.jobs)
        self.assertEqual([c.args[3] for c in self.send.await_args_list], lines)
        self.assertEqual([c.args[2]["action"] for c in self.send.await_args_list], ["quote_reply", "reply", "reply"])
        self.assertEqual(set(self.panel.get_usage_map()), {digest(t) for t in lines})

    async def test_brief_originals_keep_slots_within_candidate_limit(self):
        from retrieval import detect_response_acts
        self.assertNotIn("agree", detect_response_acts("不是的"))
        self.assertIn("agree", detect_response_acts("是的喵"))
        self.panel.import_corpus("short", "txt", [
            ("", "说吧", "甲", 0), ("", "细说", "甲", 0), ("", "怎么了", "甲", 0),
        ])
        pool = await hybrid_recall(self.panel, "有问题请教", response_act=["question"])
        pool.extend(dict(reply=f"第{i}个？", score=99, brief_act=True) for i in range(40))
        pool.extend(dict(reply=f"长篇无关内容{i}", score=99) for i in range(250))
        hits = diversify_candidates(pool)
        self.assertEqual(len(hits), 200)
        self.assertTrue({"说吧", "细说", "怎么了"} <= {h["reply"] for h in hits})
        self.assertNotIn("说吧", {h["reply"] for h in diversify_candidates(pool, recent=["说吧"])})

    async def test_tool_rejects_prose_extra_parameters_and_multiple_calls(self):
        self.configure_models()
        client = self.fake_model()
        double = self.tool_response(ids=["c001", "c002"])
        double.choices[0].message.tool_calls *= 2
        bad = [
            double, self.model_response({"action": "corpus", "ids": ["c001", "c002"]}),
            self.tool_response(ids=["c001", "c002"], chat_id="other"),
            self.tool_response("send_message", text="自由发挥"),
            self.tool_response(ids=["c001", "c999"]),
            self.tool_response(ids=["c001", "c001"]),
            self.tool_response(ids=["c001"]),
        ]
        client.chat.completions.create.side_effect = bad
        hits = [{"reply": "不忙"}, {"reply": "你说"}]
        with patch("engine.make_openai_client", return_value=client):
            eng = Engine("阿橘", self.reg.get_api_config)
            for _ in bad:
                result = await eng.decide([("m", "甲", "忙吗")], True, config=self.panel.snapshot("0"), corpus_hits=hits)
                self.assertEqual(result, {"action": "silent", "via": "unavailable"})
            await eng.close()

    async def test_burst_survives_group_chatter_and_stops_on_direct_interrupt(self):
        self.bind()
        for i, (message, expected) in enumerate([("有人打游戏吗", 3), ("阿橘 别回了", 1), ("阿橘 在吗", 1)]):
            chat = str(20001 + i)
            room = self.bot.rooms[chat]
            room.direct, room.generation, room.through = True, 1, "in" + chat
            self.store.add(room.through, chat, "甲", "来吗")
            lines = [f"{chat}第{j}条" for j in range(3)]
            async def pause(delay):
                if delay == 0.9 and self.send.await_count == 1:
                    self.assertTrue(set(lines) <= self.bot.pending_replies)
                    self.binding.handle_event(ob_msg(message, private=False, uid=20002, gid=int(chat), mid="new" + chat))
            def schedule(*args, **kwargs):
                room.generation += 1
            self.send.reset_mock()
            self.send.side_effect = ["out" + line for line in lines]
            action = dict(action="reply", source="corpus", bubbles=lines)
            with patch.object(self.engine, "decide", return_value=action), patch.object(self.bot, "schedule", side_effect=schedule), patch("bot.asyncio.sleep", side_effect=pause):
                await self.bot.respond("group", chat, chat, room, 1, 0)
            self.assertGreater(room.generation, 1)
            self.assertEqual([c.args[3] for c in self.send.await_args_list], lines[:expected])
            self.assertFalse(self.bot.pending_replies)
            self.assertEqual([self.panel.reply_cooling(line) for line in lines], [j < expected for j in range(3)])

    def test_burst_size_originals_order_and_cooldown(self):
        cfg = self.panel.snapshot("0")
        pool = {f"c{i}": {"reply": f"原话{i}"} for i in range(6)}
        for n in range(2, 6):
            ids = list(pool)[:n][::-1]
            result = parse({"action": "corpus", "ids": ids}, cfg, "m", {"reply"}, pool)
            self.assertEqual(result["bubbles"], [pool[k]["reply"] for k in ids])
        for invalid in ({"ids": ["c0"]}, {"ids": list(pool)}, {"ids": ["c0", "c0"]},
                        {"ids": ["c2", "c7"]}, {"say": ["原话0", "编的"]}, {"id": "c0"},
                        {"say": ["原话0", "原话0"]}, {"ids": ["c0", "c2"], "say": ["自创"]}):
            self.assertIsNone(parse({"action": "corpus", **invalid}, cfg, "m", {"reply"}, pool))
        cfg["cooling"] = {digest("原话1")}
        self.assertIsNone(parse({"action": "corpus", "ids": ["c0", "c1"]}, cfg, "m", {"reply"}, pool))

    async def test_natural_short_answer_survives_critic_and_invalid_combo_stays_silent(self):
        self.configure_models()
        client = self.fake_model()
        client.chat.completions.create.side_effect = [
            self.tool_response(ids=["c004", "c002", "c003"]),
            self.model_response({"verdict": "revise", "ids": ["c004", "c003"]}),
            self.tool_response(ids=["c001", "c003"]),
            self.model_response({"verdict": "revise", "ids": ["c004", "c003"]}),
        ]
        cfg = self.panel.snapshot("0")
        cfg["reply_intent"] = "让对方知道我愿意听他说"
        rows = [("id", "甲", "你现在忙吗？有个事情想问你")]
        hits = [dict(reply=t, trigger="", score=1, speaker="甲", burst=[t, "无关补充"])
                for t in ("我还在忙", "问你个事情", "说呗", "不忙")]
        with patch("engine.make_openai_client", return_value=client):
            eng = Engine("阿橘", self.reg.get_api_config)
            first = await eng.decide(rows, True, config=cfg, corpus_hits=hits)
            invalid = await eng.decide(rows, True, config=cfg, corpus_hits=hits)
            await eng.close()
        self.assertEqual(first["bubbles"], ["不忙", "说呗"])
        self.assertEqual(invalid["action"], "silent")
        main = json.loads(client.chat.completions.create.await_args_list[0].kwargs["messages"][1]["content"])
        self.assertNotIn("burst", main["corpus"]["c003"])
        self.assertEqual(main["reply_to"], ["甲", "你现在忙吗？有个事情想问你"])
        review = json.loads(client.chat.completions.create.await_args_list[1].kwargs["messages"][1]["content"])
        self.assertEqual(review["choices"]["c004"], "不忙")

    async def test_persona_memory_build_persistence_and_prompt_injection(self):
        from retrieval import build_persona_memory

        self.panel.import_corpus(
            "prof",
            "txt",
            [("", f"今天刷算法题第{i}道，写完就去吃宵夜", "甲", 0) for i in range(12)],
        )
        self.configure_models()
        batch_note = self.model_response("1) 算法竞赛背景 2) 爱自嘲冷幽默")
        synth_json = self.model_response(
            {
                "summary": "你是一个热衷刷算法题、爱吃宵夜的冷幽默群友，习惯自嘲接梗。",
                "traits": ["冷幽默", "爱自嘲", "夜猫子"],
                "style": "短句吐槽，不爱一本正经回答。",
                "interests": ["算法", "宵夜"],
                "catchphrases": ["写完就去吃"],
            }
        )
        fake = NS(
            chat=NS(completions=NS(create=AsyncMock(side_effect=[batch_note, synth_json]))),
            embeddings=NS(create=AsyncMock()),
            close=AsyncMock(),
        )
        mem = await build_persona_memory(self.panel, fake, "chat", sample_limit=20, batch_size=20)
        self.assertEqual(mem["sample_count"], 12)
        self.assertIn("冷幽默", mem["traits"])
        self.assertTrue((self.panel.folder / "persona_memory.md").is_file())

        snap = self.panel.snapshot("0")
        self.assertIn("冷幽默群友", snap["persona_memory"])

        # Confirm persona_memory is injected into both plan_retrieval and decide system prompts
        plan_resp = self.model_response({"queries": ["刷题 宵夜", "写完 躺平"], "mood": "调侃"})
        dec_resp = self.tool_response("stay_silent")
        fake2 = NS(
            chat=NS(completions=NS(create=AsyncMock(side_effect=[plan_resp, dec_resp]))),
            embeddings=NS(create=AsyncMock()),
            close=AsyncMock(),
        )
        with patch("engine.make_openai_client", return_value=fake2):
            eng = Engine("测试", self.reg.get_api_config)
            try:
                hits, _ = await search_corpus_for_rows(
                    self.panel, [("m1", "群友", "今晚干嘛")], eng, True, snap, "0"
                )
                await eng.decide([("m1", "群友", "今晚干嘛")], True, config=snap, corpus_hits=hits)
            finally:
                await eng.close()
        self.assertIn("冷幽默群友", fake2.chat.completions.create.await_args_list[0].kwargs["messages"][0]["content"])
        self.assertIn("冷幽默群友", fake2.chat.completions.create.await_args_list[1].kwargs["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
