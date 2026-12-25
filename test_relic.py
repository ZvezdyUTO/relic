"""Offline unit & integration test suite for Relic."""

import asyncio
import base64
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from PIL import Image

import bot as bot_mod
import engine as engine_mod
import setup_napcat
from app import BotManager, EnrichmentJob, create_app
from bot import Bot, Store, search_corpus_for_rows
from engine import BOT_SPEAKER, OWNER_SPEAKER, Engine, parse, read_reply_call, reply_tools
from importer import extract_pairs, extract_solo_entries, is_solo_speaker_records, parse_chat_log
from media import Vision, labels, poster, save_sticker_bytes
from napcat import (
    NapCatWebUIClient,
    OneBotBridge,
    OneBotSender,
    parse_onebot_message,
    render_qr_data_uri,
    validate_media_url,
)
from panel_store import COOLDOWN, Panel, digest
from registry import Registry
from retrieval import (
    build_persona_memory,
    diversify_candidates,
    enrich_corpus,
    hybrid_recall,
    vector_model_key,
)

ORIGIN = "http://127.0.0.1:18785"
MUT_HEADERS = {"Origin": ORIGIN, "X-Relic": "1"}


def _make_png_bytes(color=(30, 180, 140)):
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def _fake_tool_resp(name, args_dict):
    call = SimpleNamespace(
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(args_dict, ensure_ascii=False)),
    )
    msg = SimpleNamespace(content="", tool_calls=[call])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


def _fake_text_resp(text):
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class TestRegistryAndMigration(unittest.TestCase):
    def test_multi_bot_isolation_and_account_mix_guard(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            reg.register("char_a", "角色A", "ws://127.0.0.1:18786", self_id="100001", owner="200001")
            reg.register("char_b", "角色B", "ws://127.0.0.1:19786", self_id="100002")

            pa, pb = reg.panel("char_a"), reg.panel("char_b")
            pa.apply_import_atomic("a.txt", "txt", [("你好", "我是A的原话", "A", 1000)])
            pb.apply_import_atomic("b.txt", "txt", [("你好", "我是B的原话", "B", 1000)])

            self.assertEqual(pa.list_batches()["total_pairs"], 1)
            self.assertEqual(pb.list_batches()["total_pairs"], 1)
            self.assertNotEqual(pa.search_corpus("你好")[0]["reply"], pb.search_corpus("你好")[0]["reply"])

            # Account-mix guard prevents overwriting an existing bot_id with a different QQ
            with self.assertRaises(ValueError):
                reg.register("char_a", "角色A", "ws://127.0.0.1:18786", self_id="999999")

            # Explicit owner clear works
            reg.register("char_a", "角色A", "ws://127.0.0.1:18786", clear_owner=True)
            self.assertIsNone(reg.get("char_a")["owner"])

    def test_origin_change_secret_guards(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            reg.register(
                "char_a",
                "角色A",
                "ws://127.0.0.1:18786",
                http_url="http://127.0.0.1:18787",
                access_token="secret-token-123",
                webui_url="http://127.0.0.1:6199",
                webui_token="webui-tok-123",
            )
            with self.assertRaises(ValueError):
                reg.register("char_a", "角色A", "ws://127.0.0.1:19999")
            with self.assertRaises(ValueError):
                reg.update_webui("char_a", "http://127.0.0.1:6200")

            reg.save_api_config("https://api.example.com/v1", "sk-1234567890", "chat-1", "")
            with self.assertRaises(ValueError):
                reg.save_api_config("https://evil.example.net/v1", "", "chat-1", "")

    def test_legacy_panel_migration_preserves_corpus_and_defaults_strict_whitelist(self):
        with tempfile.TemporaryDirectory() as td:
            bot_dir = Path(td) / "legacy_bot"
            bot_dir.mkdir()
            p = Panel(bot_dir)
            asset_id, fname = save_sticker_bytes(bot_dir, _make_png_bytes())
            p.add_asset(asset_id, fname, "u1", 1000, fname)
            p.apply_import_atomic("old.jsonl", "onebot", [("", "历史原话测试", "u1", 1000)])
            legacy_body = {
                "profiles": {"0": [0, 1, 1, True]},
                "bank": [[{"id": "q01", "text": "旧语录", "on": True}], [{"id": asset_id, "text": "哈哈", "on": True}]],
                "persona": "旧设定",
                "quiet_hours": [8, 22],
                "disabled_groups": ["123456"],
                "auto_collect": {"enabled": True, "targets": ["555555"]},
                "live_reply": True,
            }
            with p.db() as db:
                db.execute("UPDATE settings SET rev=5, body=? WHERE id=1", (json.dumps(legacy_body),))

            p2 = Panel(bot_dir)
            rev, st = p2.state()
            self.assertEqual(rev, 5)
            self.assertEqual(st["enabled_groups"], [])
            self.assertFalse(st["stickers_enabled"])
            self.assertEqual(len(st["stickers"]), 1)
            self.assertEqual(st["proactive_interval"], 600)
            self.assertEqual(st["auto_collect"], {"enabled": True, "targets": ["555555"]})
            self.assertTrue(st["live_reply"])
            self.assertEqual(p2.list_batches()["total_pairs"], 1)
            # Stickers are hidden from snapshot until stickers_enabled=True
            snap = p2.snapshot("123456")
            self.assertFalse(snap["enabled"])
            self.assertEqual(snap["labels"], {})


class TestNapCatAndMedia(unittest.IsolatedAsyncioTestCase):
    def test_parse_onebot_at_only_and_media(self):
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

    def test_render_qr_data_uri(self):
        uri = render_qr_data_uri("https://xui.ptlogin2.qq.com/ssl/ptqrshow?t=1")
        self.assertTrue(uri.startswith("data:image/svg+xml;base64,"))
        self.assertEqual(render_qr_data_uri("data:image/svg+xml;base64,PHN2Zz4="), "")

    async def test_validate_media_url_ssrf(self):
        with self.assertRaises(ValueError):
            await validate_media_url("http://127.0.0.1:9999/secret.png")
        with self.assertRaises(ValueError):
            await validate_media_url("https://evil.example.com/a.png")
        # Configured NapCat HTTP origin is allowed
        ok = await validate_media_url(
            "http://127.0.0.1:18787/files/a.png",
            allowed_http_origin=("http", "127.0.0.1", 18787),
        )
        self.assertTrue(ok)

    async def test_lookup_message_enforces_group_boundary(self):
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
        sender = OneBotSender(bridge, Path("/tmp"))
        # Wrong group rejected
        self.assertIsNone(await sender.lookup_message("111111", "555"))
        # Matching group accepted
        info = await sender.lookup_message("999999", "555")
        self.assertIsNotNone(info)
        self.assertEqual(info["speaker"], "路人")
        self.assertEqual(info["text"], "秘密消息")


class TestStoreAndBotFlow(unittest.IsolatedAsyncioTestCase):
    def test_full_history_and_dynamic_context_window(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "state.db")
            now = int(time.time())
            # Insert a 30-day-old message -> must NOT be pruned
            store.add("old1", "g1", "老群友", "三十天前的伏笔", ts=now - 30 * 86400, uid="101")
            # Insert 20 active messages within 10 minutes
            for i in range(20):
                store.add(f"m{i}", "g1", f"群友{i%3}", f"消息内容 {i}", ts=now - (20 - i) * 20, uid=str(200 + i % 3))

            # Old message is still present
            old_parent = store.parent("g1", "old1")
            self.assertIsNotNone(old_parent)
            self.assertEqual(old_parent[2], "三十天前的伏笔")

            # Active window keeps all 20 recent messages, stops before 30-day gap
            rows = store.recent("g1")
            self.assertEqual(len(rows), 20)
            self.assertEqual(rows[0][0], "m0")

            # Pinning old quote is passed structurally; Store.recent keeps pure text and deterministic target
            rows_q = store.recent("g1", through="m19")
            self.assertEqual(rows_q[-1][0], "m19")
            self.assertFalse(rows_q[-1][2].startswith("[回复 m"))

            # Delayed message with older ts (even behind 40 newer messages) stays pinned as rows[-1]
            for j in range(40):
                store.add(f"newer_{j}", "g1", "群友", f"新消息 {j}", ts=now + 100 + j, uid="301")
            store.add("delayed_target", "g1", "延迟群友", "延迟到达的提问", ts=now - 50, uid="302")
            rows_delayed = store.recent("g1", through="delayed_target")
            self.assertEqual(rows_delayed[-1][0], "delayed_target")
            self.assertEqual(rows_delayed[-1][2], "延迟到达的提问")

            # Cross-group identical message IDs never leak media across groups
            store.add("same_mid", "g1", "群友A", "群A纯文字", ts=now + 200, uid="401")
            store.cache_external_message(
                "same_mid", "g2", "群友B", "[图片]", ts=now + 201, uid="402", files=[("image", "https://qpic.cn/b.png")]
            )
            self.assertIsNone(store.media_for("g1", "same_mid", None, "看图"))
            self.assertIsNotNone(store.media_for("g2", "same_mid", None, "看图"))

            # Backfilled message never pollutes last_other_utterance for auto-collect
            store.add("live_a", "g2", "真人A", "刚刚的真实前文", ts=now + 202, uid="403")
            store.cache_external_message("bf_old", "g2", "历史人", "两分钟前的回溯消息", ts=now + 205, uid="404")
            store.add("live_b", "g2", "目标B", "接话", ts=now + 206, uid="405")
            prev = store.last_other_utterance("g2", "405", "live_b")
            self.assertIsNotNone(prev)
            self.assertEqual(prev[0], "live_a")
            store.db.close()

    async def test_strict_whitelist_observe_auto_collect_and_instant_at(self):
        with tempfile.TemporaryDirectory() as td:
            p = Panel(Path(td))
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
            store = Store(Path(td) / "state.db")
            sent = []

            class FakeSend:
                stickers = {}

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

            seen_decide = []

            class FakeEngine:
                name = "银手"
                model = "mock-chat"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                def embedding_base_url(self):
                    return ""

                async def plan_retrieval(self, rows, direct, config, **kw):
                    return {"queries": ["在啊怎么了", "刚看见消息", "我怎么记得不是这样", "你别瞎说啊"], "mood": "自然"}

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

            b = Bot(store, FakeEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
            b.panel = p

            # 1. Non-whitelisted group -> discovers room, ignores message & does not reply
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
                    "message": [{"type": "at", "data": {"qq": "10001"}}, {"type": "text", "data": {"text": "在吗"}}],
                }
            )
            await asyncio.gather(*list(b.jobs | b.bg_jobs))
            self.assertIn("111111", p.list_rooms())
            self.assertEqual(len(sent), 0)
            self.assertIsNone(store.parent("111111", "m_blocked"))

            # 2. Enable group 111111 in Observe mode + auto_collect -> collects plain text, skips images, no reply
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
            self.assertEqual(p.list_batches()["total_pairs"], 6)  # +1 text only, image skipped

            # 3. Switch to Live mode -> @ + unseen quoted message resolves via get_msg and replies fast!
            st["live_reply"] = True
            rev = p.save(rev, st)

            with patch.object(bot_mod, "DIRECT_DELAY", 0.02):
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
                # Unrelated chatter right after direct @ must NOT cancel the direct reply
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
            # Remote quoted message was cached into local state.db
            self.assertIsNotNone(store.parent("111111", "remote_q1"))

            # 4. Quote pre-restart bot message WITHOUT @ -> auto-promoted to direct turn!
            sent.clear()
            seen_decide.clear()
            with p.db() as db:
                db.execute("DELETE FROM corpus_usage")  # reset cooldown for next assertion
            with patch.object(bot_mod, "DIRECT_DELAY", 0.02):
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
                await asyncio.sleep(0.08)
                await asyncio.gather(*list(b.jobs | b.bg_jobs))

            self.assertEqual(len(sent), 2)
            self.assertEqual(seen_decide[0][1], (BOT_SPEAKER, "我昨天说的那句话"))
            store.db.close()


class TestEngineRetrievalAndStickersToggle(unittest.IsolatedAsyncioTestCase):
    async def test_function_calling_critic_and_opt_in_stickers(self):
        corpus_map = {
            "c001": {"reply": "真的假的", "speaker": "u1", "trigger": ""},
            "c002": {"reply": "我怎么不太信", "speaker": "u1", "trigger": ""},
            "c003": {"reply": "顺便问下隔壁楼下快递到了吗", "speaker": "u1", "trigger": ""},
        }
        # Without stickers enabled, send_sticker is NOT exposed
        tools_no_stk = reply_tools(corpus_map, {})
        names = [t["function"]["name"] for t in tools_no_stk]
        self.assertEqual(names, ["reply_with_corpus", "stay_silent"])

        # With stickers enabled, send_sticker IS exposed
        tools_with_stk = reply_tools(corpus_map, {"s1": "笑死"})
        self.assertIn("send_sticker", [t["function"]["name"] for t in tools_with_stk])

        # Plain prose (no tool_calls) is rejected -> never sent
        self.assertIsNone(read_reply_call(_fake_text_resp("模型自由编造的话").choices[0].message, tools_no_stk))

        # Critic revise keeps only approved subset in original order
        eng = Engine("银手", lambda: {"rev": 1, "base_url": "https://api.test/v1", "api_key": "k", "chat_model": "m"})
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        side_effect=[
                            _fake_tool_resp("reply_with_corpus", {"ids": ["c001", "c002", "c003"]}),
                            _fake_text_resp('{"verdict":"revise","ids":["c001","c002"]}'),
                        ]
                    )
                )
            ),
            close=AsyncMock(),
        )
        with patch.object(engine_mod, "make_openai_client", return_value=fake_client):
            act = await eng.decide(
                [("m1", "张三", "我中彩票了")],
                True,
                config={"labels": {}, "tone": "自然", "persona_memory": "爱吐槽"},
                corpus_hits=list(corpus_map.values()),
                quoted_message=("李四", "买张试试"),
                visual="截图、庆祝、开心",
            )
            self.assertEqual(act["action"], "reply")
            self.assertEqual(act["bubbles"], ["真的假的", "我怎么不太信"])
            self.assertEqual(act["meta"]["critic"], "revise")
            # Verify quoted_message, image_tags, and persona_memory are structured data fields
            first_msg = fake_client.chat.completions.create.call_args_list[0].kwargs["messages"]
            self.assertNotIn("爱吐槽", first_msg[0]["content"])
            first_payload = json.loads(first_msg[1]["content"])
            self.assertEqual(first_payload["quoted_message"], ["李四", "买张试试"])
            self.assertEqual(first_payload["image_tags"], "截图、庆祝、开心")
            self.assertEqual(first_payload["persona_memory"], "爱吐槽")
            # Critic also receives image_tags and quoted_message
            critic_payload = json.loads(fake_client.chat.completions.create.call_args_list[1].kwargs["messages"][1]["content"])
            self.assertEqual(critic_payload["image_tags"], "截图、庆祝、开心")
            self.assertEqual(critic_payload["quoted_message"], ["李四", "买张试试"])
        await eng.close()

    async def test_retrieval_cooldown_and_persona_memory(self):
        with tempfile.TemporaryDirectory() as td:
            p = Panel(Path(td))
            pairs = [
                ("考试难吗", "太难了汗流浃背了", "u1", 1000),
                ("考试难吗", "我直接摆了", "u1", 1005),
                ("今天吃啥", "随便对付一口吧", "u1", 2000),
                ("好强", "哪有我菜死了", "u1", 3000),
            ]
            p.apply_import_atomic("chat.jsonl", "onebot", pairs)
            p.record_corpus_usage("g1", "太难了汗流浃背了", now=int(time.time()))

            usage = p.get_usage_map()
            pool = await hybrid_recall(p, "考试怎么样", queries=["我直接摆了", "太难了"], response_act=["self_mock"], usage=usage)
            hits = diversify_candidates(pool, usage, top_k=10)
            replies = [h["reply"] for h in hits]
            self.assertNotIn("太难了汗流浃背了", replies)
            self.assertIn("我直接摆了", replies)

            # Persona memory build persists to DB + markdown mirror
            fake_client = SimpleNamespace(
                chat=SimpleNamespace(
                    completions=SimpleNamespace(
                        create=AsyncMock(
                            side_effect=[
                                _fake_text_resp("观察笔记：喜欢自嘲、短句快节奏"),
                                _fake_text_resp(
                                    json.dumps(
                                        {
                                            "summary": "你是一个爱自嘲的群友，说话短促直接。",
                                            "traits": ["自嘲", "幽默"],
                                            "style": "短句连发",
                                            "interests": ["写代码"],
                                            "catchphrases": ["汗流浃背了", "摆了"],
                                        },
                                        ensure_ascii=False,
                                    )
                                ),
                            ]
                        )
                    )
                )
            )
            mem = await build_persona_memory(p, fake_client, "mock-model", sample_limit=20)
            self.assertIn("自嘲", mem["summary"])
            self.assertTrue((Path(td) / "persona_memory.md").is_file())
            self.assertIn("说话风格：短句连发", p.snapshot("g1")["persona_memory"])

    def test_importer_solo_mode_never_mis_pairs_adjacent_self_lines(self):
        jsonl = "\n".join(
            json.dumps({"user_id": 1874, "nickname": "本人", "time": 1700000000 + i * 10, "message": txt})
            for i, txt in enumerate(["第一句原话在这里", "第二句完全独立的话", "第三句测试原话"])
        )
        fmt, recs = parse_chat_log(jsonl, filename="solo.jsonl")
        self.assertEqual(fmt, "jsonl")
        self.assertTrue(is_solo_speaker_records(recs))
        self.assertEqual(extract_pairs(recs), [])
        solo = extract_solo_entries(recs)
        self.assertEqual(len(solo), 3)
        self.assertTrue(all(trig == "" for trig, _, _, _ in solo))


class TestFastAPISecurityAndEndpoints(unittest.TestCase):
    def test_direct_access_security_headers_and_full_api_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            fake_napcat = SimpleNamespace(
                probe_status=AsyncMock(
                    return_value={"configured": True, "has_webui": True, "state": "online", "online": True, "uin": "10001"}
                ),
                refresh_qrcode=AsyncMock(
                    return_value={"configured": True, "has_webui": True, "state": "waiting_qr", "online": False, "has_qrcode": True}
                ),
                quick_login=AsyncMock(return_value={"ok": True, "uin": "10001"}),
                fetch_group_list=AsyncMock(return_value=[("888888", "同步测试群")]),
            )
            app = create_app(
                reg,
                ORIGIN,
                api_tester=AsyncMock(return_value={"ok": True, "latency_ms": 42, "reply": "OK"}),
                napcat_client=fake_napcat,
                auto_connect=False,
            )
            with TestClient(app, base_url=ORIGIN) as client:
                # 1. Security headers & Host/CSRF protection
                r = client.get("/api/overview")
                self.assertEqual(r.status_code, 200)
                self.assertIn("default-src 'none'", r.headers["content-security-policy"])
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")

                bad_host = client.get("/api/overview", headers={"Host": "evil.com"})
                self.assertEqual(bad_host.status_code, 403)

                no_hdr = client.post("/api/bots", json={"bot_id": "x1", "ws_url": "ws://127.0.0.1:3001"})
                self.assertEqual(no_hdr.status_code, 403)

                bad_origin = client.post(
                    "/api/bots",
                    json={"bot_id": "x1", "ws_url": "ws://127.0.0.1:3001"},
                    headers={"Origin": "https://evil.example", "X-Relic": "1"},
                )
                self.assertEqual(bad_origin.status_code, 403)

                # 2. Create character, sync groups, save whitelist + opt-in sticker
                c = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "v_silver",
                        "name": "银手",
                        "ws_url": "ws://127.0.0.1:18786",
                        "http_url": "http://127.0.0.1:18787",
                        "webui_url": "http://127.0.0.1:6199",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(c.status_code, 200)

                sync = client.post("/api/bots/v_silver/groups/sync", json={}, headers=MUT_HEADERS)
                self.assertEqual(sync.status_code, 200)
                self.assertIn("888888", sync.json()["groups"])

                # Upload sticker
                b64 = base64.b64encode(_make_png_bytes()).decode("ascii")
                up = client.post(
                    "/api/bots/v_silver/sticker/upload",
                    json={"data_base64": b64},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(up.status_code, 200)
                stk_id = up.json()["id"]
                img_resp = client.get(f"/api/bots/v_silver/asset/{stk_id}")
                self.assertEqual(img_resp.status_code, 200)
                self.assertEqual(img_resp.headers["content-type"], "image/jpeg")

                # Save whitelist (including a manual group ID) & enable stickers
                st_resp = client.get("/api/bots/v_silver/state").json()
                new_st = dict(
                    st_resp["state"],
                    live_reply=True,
                    enabled_groups=["888888", "777777"],
                    stickers_enabled=True,
                    stickers=[{"id": stk_id, "text": "绷不住了", "on": True}],
                )
                sv = client.post(
                    "/api/bots/v_silver/save",
                    json={"rev": st_resp["rev"], "state": new_st},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(sv.status_code, 200)
                self.assertIn("777777", sv.json()["groups"])

                # Import corpus + simulate with quoted_message (offline local mode)
                sample_log = "\n".join(
                    [
                        "2025-05-01 12:00:00 路人(10001)",
                        "今天午饭吃啥",
                        "2025-05-01 12:00:05 银手(10002)",
                        "随便吃点牛肉面吧",
                        "2025-05-01 12:00:08 银手(10002)",
                        "再加个卤蛋",
                    ]
                )
                imp = client.post(
                    "/api/bots/v_silver/import/apply",
                    json={"content": sample_log, "filename": "lunch.txt", "target_speaker": "银手"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(imp.status_code, 200)
                self.assertGreaterEqual(imp.json()["pairs_added"], 1)

                sim = client.post(
                    "/api/bots/v_silver/simulate",
                    json={
                        "message": "真的吗",
                        "quoted_message": ["路人", "今天午饭吃啥"],
                        "direct": True,
                        "use_model": False,
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(sim.status_code, 200)
                self.assertEqual(sim.json()["action"]["action"], "reply")

                # NapCat status + API config save/test
                ns = client.get("/api/bots/v_silver/napcat/status")
                self.assertEqual(ns.status_code, 200)
                self.assertTrue(ns.json()["online"])

                ac = client.post(
                    "/api/api-config",
                    json={
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key": "sk-test-1234567890",
                        "chat_model": "deepseek-chat",
                        "vision_model": "gpt-4o-mini",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(ac.status_code, 200)
                self.assertTrue(ac.json()["api"]["vision_ready"])

                ts = client.post("/api/api-config/test", json={}, headers=MUT_HEADERS)
                self.assertEqual(ts.status_code, 200)
                self.assertTrue(ts.json()["ok"])

                # Delete character
                dl = client.delete("/api/bots/v_silver", headers=MUT_HEADERS)
                self.assertEqual(dl.status_code, 200)

    def test_optional_admin_token_auth(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            app = create_app(reg, ORIGIN, auto_connect=False, admin_token="top-secret-token")
            with TestClient(app, base_url=ORIGIN) as client:
                self.assertEqual(client.get("/api/overview").status_code, 401)
                ok = client.get("/api/overview", headers={"X-Admin-Token": "top-secret-token"})
                self.assertEqual(ok.status_code, 200)


class TestHardeningRegressions(unittest.IsolatedAsyncioTestCase):
    def test_env_namespace_isolation_never_mixes_relic_url_with_tuner_key(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            env = {
                "TUNER_BASE_URL": "https://old.example/v1",
                "TUNER_API_KEY": "sk-legacy-secret",
                "RELIC_BASE_URL": "https://new.example/v1",
            }
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("RELIC_API_KEY", None)
                cfg = reg.get_api_config()
                self.assertEqual(cfg["base_url"], "https://new.example/v1")
                self.assertEqual(cfg["api_key"], "")

    def test_setup_napcat_per_bot_isolation_and_safe_corpus_mount(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            i1 = setup_napcat.ensure_napcat_instance(bot_id="qq_main", webui_port=6199, ws_port=18786, http_port=18787, data_dir=data_dir)
            i2 = setup_napcat.ensure_napcat_instance(bot_id="role2", webui_port=6200, ws_port=18788, http_port=18789, data_dir=data_dir)
            self.assertNotEqual(i1["instance_dir"], i2["instance_dir"])
            self.assertNotEqual(i1["access_token"], i2["access_token"])
            self.assertNotEqual(i1["webui_token"], i2["webui_token"])

            # Mounting offline corpus preserves existing settings/whitelist/persona/live_reply
            src_panel = Panel(data_dir / "offline_src")
            src_panel.apply_import_atomic("s.jsonl", "jsonl", [("", "离线语料原话", "u1", 1000)])
            srev, sst = src_panel.state()
            sst["enabled_groups"] = ["999999"]
            sst["auto_collect"] = {"enabled": True, "targets": ["888888"]}
            src_panel.save(srev, sst)

            dst_panel = Panel(data_dir / "role2")
            drev, dst = dst_panel.state()
            dst["enabled_groups"] = ["123456"]
            dst["persona"] = "自定义角色"
            dst["live_reply"] = True
            dst_panel.save(drev, dst)

            setup_napcat.provision_bot(
                i2, bot_id="role2", bot_name="角色2", data_dir=data_dir, mount_offline_corpus=str(src_panel.path)
            )
            _, after = Panel(data_dir / "role2").state()
            self.assertEqual(after["enabled_groups"], ["123456"])
            self.assertEqual(after["persona"], "自定义角色")
            self.assertTrue(after["live_reply"])
            self.assertEqual(after["auto_collect"]["targets"], [])
            self.assertEqual(Panel(data_dir / "role2").list_batches()["total_pairs"], 1)

    async def test_event_self_id_observe_private_and_sticker_hot_toggle(self):
        with tempfile.TemporaryDirectory() as td:
            p = Panel(Path(td))
            asset_id, fname = save_sticker_bytes(Path(td), _make_png_bytes())
            p.add_asset(asset_id, fname, "u1", 1000, fname)
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = False
            st["stickers_enabled"] = True
            st["stickers"] = [{"id": asset_id, "text": "笑死", "on": True}]
            st["auto_collect"] = {"enabled": True, "targets": ["55555"]}
            rev = p.save(rev, st)

            store = Store(Path(td) / "state.db")
            sent = []

            class FakeSend:
                stickers = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    sent.append((chat_type, chat_id, action["action"], line))
                    return f"s{len(sent)}"

            class SlowStickerEngine:
                name = "银手"
                model = "mock"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": [], "mood": ""}

                async def decide(self, *a, **kw):
                    # Toggle stickers OFF while inference is in flight!
                    nonlocal rev
                    cur_rev, cur_st = p.state()
                    cur_st["stickers_enabled"] = False
                    rev = p.save(cur_rev, cur_st)
                    return {"action": "sticker", "id": asset_id, "via": "model"}

            b = Bot(store, SlowStickerEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
            b.panel = p

            # 1. Wrong OR missing self_id event is dropped completely (not stored, not auto-collected)
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10002,
                    "group_id": 111111,
                    "user_id": 55555,
                    "message_id": "cross_acct",
                    "message": [{"type": "text", "data": {"text": "跨账号污染语料测试"}}],
                }
            )
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 111111,
                    "user_id": 55555,
                    "message_id": "missing_self",
                    "message": [{"type": "text", "data": {"text": "缺账号字段的污染语料"}}],
                }
            )
            # Bare @bot and STOP_TURN commands are never auto-collected
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10001,
                    "group_id": 111111,
                    "user_id": 55555,
                    "message_id": "bare_at_cmd",
                    "message": [{"type": "at", "data": {"qq": "10001"}}],
                }
            )
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "self_id": 10001,
                    "group_id": 111111,
                    "user_id": 55555,
                    "message_id": "stop_cmd",
                    "message": [{"type": "at", "data": {"qq": "10001"}}, {"type": "text", "data": {"text": "别回了"}}],
                }
            )
            # 2. Observe mode blocks owner private reply too
            b.receive(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "self_id": 10001,
                    "user_id": 90001,
                    "message_id": "priv_obs",
                    "message": [{"type": "text", "data": {"text": "私聊测试"}}],
                }
            )
            await asyncio.gather(*list(b.jobs | b.bg_jobs))
            self.assertIsNone(store.parent("111111", "cross_acct"))
            self.assertIsNone(store.parent("111111", "missing_self"))
            self.assertEqual(p.list_batches()["total_pairs"], 0)
            self.assertEqual(len(sent), 0)

            # 3. Live mode + stickers toggled OFF mid-turn -> sticker is NOT sent
            st["live_reply"] = True
            rev = p.save(rev, st)
            with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 66666,
                        "message_id": "m_stk",
                        "message": [{"type": "at", "data": {"qq": "10001"}}, {"type": "text", "data": {"text": "发表情包"}}],
                    }
                )
                await asyncio.gather(*list(b.jobs | b.bg_jobs))
            self.assertEqual(len(sent), 0)
            store.db.close()

    async def test_bot_manager_concurrent_start_stop_and_job_immediate_cancel(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            reg.register("b1", "角色1", "ws://127.0.0.1:19991")
            mgr = BotManager(reg, NapCatWebUIClient(), auto_connect=True)

            live_bridges = []

            class FakeBridge:
                def __init__(self, *a, **kw):
                    self.connected = False
                    self.stopped = asyncio.Event()
                    live_bridges.append(self)

                async def run(self):
                    await self.stopped.wait()

                def stop(self):
                    self.stopped.set()

            with patch("app.OneBotBridge", FakeBridge):
                await asyncio.gather(mgr.start_bot("b1"), mgr.start_bot("b1"))
                self.assertEqual(len(mgr.runtimes), 1)
                running_cnt = sum(1 for br in live_bridges if not br.stopped.is_set())
                self.assertEqual(running_cnt, 1)
                await mgr.stop_bot("b1")
                self.assertEqual(len(mgr.runtimes), 0)
                self.assertTrue(all(br.stopped.is_set() for br in live_bridges))

            # Immediate cancel of EnrichmentJob before first loop tick -> running is False
            job = EnrichmentJob()
            job.start(reg.panel("b1"), {"api_key": "k", "base_url": "https://x.test/v1", "chat_model": "m", "embedding_model": ""}, {"do_cards": True, "do_vectors": False})
            job.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            self.assertFalse(job.running)

    async def test_late_backfill_cannot_preempt_newer_direct_and_proactive_send_is_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            p = Panel(Path(td))
            p.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("问题A", "回复A1原话", "u1", 1000),
                    ("问题A", "回复A2原话", "u1", 1005),
                    ("问题B", "回复B1原话", "u1", 1010),
                    ("问题B", "回复B2原话", "u1", 1015),
                ],
            )
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = True
            st["proactive_interval"] = 30
            p.save(rev, st)

            store = Store(Path(td) / "state.db")
            # Backfilled message upgrades cleanly when real live event arrives
            store.cache_external_message("early_m", "111111", "路人", "旧内容", ts=0, uid="222")
            self.assertEqual(store.add("early_m", "111111", "路人", "真实内容", ts=int(time.time()), uid="222"), 1)
            self.assertTrue(any(r[0] == "early_m" for r in store.recent("111111")))

            gate_lookup = asyncio.Event()
            sent = []

            class FakeSend:
                stickers = {}

                async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                    sent.append((action.get("target"), line))
                    return f"sent_{len(sent)}"

                async def lookup_message(self, chat, mid, **kw):
                    await gate_lookup.wait()
                    return {
                        "mid": str(mid),
                        "uid": "10001",
                        "speaker": BOT_SPEAKER,
                        "text": "我以前说过的话",
                        "files": [],
                        "ts": int(time.time()) - 500,
                    }

            class FakeEngine:
                name = "银手"
                model = "mock"
                vision = ""

                def embedding_provider(self):
                    return None, ""

                async def plan_retrieval(self, *a, **kw):
                    return {"queries": ["回复B1原话", "回复B2原话"], "mood": "自然"}

                async def decide(self, rows, direct, **kw):
                    if rows[-1][0] == "m_newer_b":
                        return {"action": "reply", "bubbles": ["回复B1原话", "回复B2原话"], "source": "corpus", "via": "model"}
                    return {"action": "reply", "bubbles": ["回复A1原话", "回复A2原话"], "source": "corpus", "via": "model"}

            b = Bot(store, FakeEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
            b.panel = p

            with patch.object(bot_mod, "DIRECT_DELAY", 0.01):
                # Old message A triggers slow get_msg backfill
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 60001,
                        "message_id": "m_older_a",
                        "message": [{"type": "reply", "data": {"id": "old_bot_msg"}}, {"type": "text", "data": {"text": "这是啥"}}],
                    }
                )
                # Newer direct @ B arrives before A's get_msg finishes
                b.receive(
                    {
                        "post_type": "message",
                        "message_type": "group",
                        "self_id": 10001,
                        "group_id": 111111,
                        "user_id": 60002,
                        "message_id": "m_newer_b",
                        "message": [{"type": "at", "data": {"qq": "10001"}}, {"type": "text", "data": {"text": "新问题B"}}],
                    }
                )
                await asyncio.sleep(0.05)
                gate_lookup.set()
                await asyncio.gather(*list(b.jobs | b.bg_jobs))

            # Only newer B was answered; stale backfill A did NOT preempt or interrupt B!
            self.assertEqual([line for _, line in sent], ["回复B1原话", "回复B2原话"])
            store.db.close()

    async def test_dual_concurrent_unknown_quotes_and_stop_command_order(self):
        with tempfile.TemporaryDirectory() as td:
            p = Panel(Path(td))
            p.apply_import_atomic(
                "seed.jsonl",
                "jsonl",
                [
                    ("A", "回复A1", "u1", 1000),
                    ("A", "回复A2", "u1", 1005),
                    ("B", "回复B1", "u1", 1010),
                    ("B", "回复B2", "u1", 1015),
                ],
            )
            rev, st = p.state()
            st["enabled_groups"] = ["111111"]
            st["live_reply"] = True
            p.save(rev, st)

            async def _run_case(a_text, b_text, release_order):
                store = Store(Path(td) / f"s_{release_order}_{len(a_text)}_{len(b_text)}.db")
                gate_a, gate_b = asyncio.Event(), asyncio.Event()
                sent = []

                class FakeSend:
                    stickers = {}

                    async def __call__(self, chat_type, chat_id, action, line=None, index=0):
                        sent.append((action.get("target"), line))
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
                        await asyncio.sleep(0.04)
                        if rows[-1][0] == "m_b":
                            return {"action": "reply", "bubbles": ["回复B1", "回复B2"], "source": "corpus", "via": "model"}
                        return {"action": "reply", "bubbles": ["回复A1", "回复A2"], "source": "corpus", "via": "model"}

                b = Bot(store, FakeEngine(), FakeSend(), owner="90001", self_id="10001", name="银手")
                b.panel = p
                with patch.object(bot_mod, "DIRECT_DELAY", 0.02):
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
                    await asyncio.sleep(0.08)
                    await asyncio.gather(*list(b.jobs | b.bg_jobs))
                store.db.close()
                with p.db() as db:
                    db.execute("DELETE FROM corpus_usage")
                return [line for _, line in sent]

            # 1. A resolves first, newer B resolves second -> B supersedes A!
            self.assertEqual(await _run_case("问A", "问B", "a_first"), ["回复B1", "回复B2"])
            # 2. B resolves first, older A resolves second -> only B replies!
            self.assertEqual(await _run_case("问A", "问B", "b_first"), ["回复B1", "回复B2"])
            # 3. Newer B is a STOP_TURN command, A resolves first -> B cancels A, zero sent!
            self.assertEqual(await _run_case("问A", "别回了", "a_first"), [])
            # 4. Older A is a STOP_TURN command, newer B resolves first -> stale A cannot cancel B!
            self.assertEqual(await _run_case("别回了", "问B", "b_first"), ["回复B1", "回复B2"])

    def test_atomic_bind_identity_and_epoch_card_guard(self):
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td))
            reg.register("b1", "角色1", "ws://127.0.0.1:19991")
            ok, bound = reg.bind_identity("b1", "22222")
            self.assertTrue(ok)
            self.assertEqual(bound, "22222")
            ok2, bound2 = reg.bind_identity("b1", "11111")
            self.assertFalse(ok2)
            self.assertEqual(bound2, "22222")

            p = reg.panel("b1")
            p.apply_import_atomic("s.jsonl", "jsonl", [("", "测试原话", "u1", 1000)])
            cid = p.get_all_corpus_light()[0][0]
            saved = p.save_card(
                cid,
                {"intents": ["a"], "emotions": ["b"], "topics": ["c"], "synthetic_triggers": ["d", "e"]},
                should_save=lambda: False,
            )
            self.assertFalse(saved)
            self.assertEqual(p.enrichment_status()["cards_done"], 0)


if __name__ == "__main__":
    unittest.main()
