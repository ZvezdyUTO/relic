"""Tests for modular FastAPI web control plane, security gates, webhook ingress, and observability endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from relic.domain.inference import InferenceRequest
from relic.platforms.onebot.driver import OneBotV11Driver
from relic.platforms.onebot.sender import OneBotSender
from relic.platforms.registry import PlatformRegistry
from relic.platforms.webhook.driver import GenericWebhookDriver, PassiveWebhookConnection
from relic.providers.openai_compat import OpenAICompatGateway
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import MUT_HEADERS, ORIGIN, make_png_bytes


class _OfflineOneBotDriver(OneBotV11Driver):
    """Test-only OneBot driver using an in-memory passive connection so tests never connect to host ports."""

    def create_runtime_transport(
        self,
        *,
        entry,
        stickers_dir,
        on_raw_event,
        on_status,
        on_connected,
        verify_identity,
    ):
        _ = (entry, on_raw_event, on_connected, verify_identity)
        conn = PassiveWebhookConnection(on_status=on_status)
        # Keep bridge disconnected so groups/sync exercises offline HTTP fetch_group_list via fake_napcat
        conn.stop()
        dummy_bridge = SimpleNamespace(call_api=AsyncMock(return_value={}), http_url="")
        return conn, OneBotSender(dummy_bridge, stickers_dir)


def _make_offline_platforms() -> PlatformRegistry:
    reg = PlatformRegistry()
    reg.register(_OfflineOneBotDriver())
    reg.register(GenericWebhookDriver())
    return reg


class TestWebApi(unittest.TestCase):
    def test_legacy_paused_role_connects_without_changing_reply_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("legacy", "旧角色", "ws://127.0.0.1:18786")
            reg.set_active("legacy", False, "已暂停")
            panel = reg.panel("legacy")
            rev, state = panel.state()
            state["enabled_groups"] = ["123456"]
            state["live_reply"] = False
            panel.save(rev, state)
            app = create_app(reg, ORIGIN, platforms=_make_offline_platforms())
            with TestClient(app, base_url=ORIGIN) as client:
                self.assertIn("legacy", app.state.manager.runtimes)
                body = client.get("/api/bots/legacy/state").json()
                self.assertTrue(body["bot"]["active"])
                self.assertFalse(body["state"]["live_reply"])
                self.assertEqual(body["state"]["enabled_groups"], ["123456"])
                self.assertNotIn("toggleBot", client.get("/").text)
                response = client.post("/api/bots/legacy/switch", headers=MUT_HEADERS, json={"enabled": False})
                self.assertEqual(response.status_code, 404)
                self.assertIn("legacy", app.state.manager.runtimes)

    def test_security_headers_multi_platform_lifecycle_webhook_and_observability_api(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            fake_napcat = SimpleNamespace(
                probe_status=AsyncMock(
                    return_value={
                        "configured": True,
                        "has_webui": True,
                        "state": "online",
                        "online": True,
                        "uin": "10001",
                    }
                ),
                refresh_qrcode=AsyncMock(
                    return_value={
                        "configured": True,
                        "has_webui": True,
                        "state": "waiting_qr",
                        "online": False,
                        "has_qrcode": True,
                    }
                ),
                quick_login=AsyncMock(return_value={"ok": True, "uin": "10001"}),
                fetch_group_list=AsyncMock(return_value=[("888888", "同步测试群")]),
            )
            app = create_app(
                reg,
                ORIGIN,
                api_tester=AsyncMock(return_value={"ok": True, "latency_ms": 42, "reply": "OK"}),
                napcat_client=fake_napcat,
                platforms=_make_offline_platforms(),
                auto_connect=True,
            )
            with TestClient(app, base_url=ORIGIN) as client:
                # 1. Security headers, static ES modules & Host/CSRF protection
                r = client.get("/api/overview")
                self.assertEqual(r.status_code, 200)
                self.assertIn("default-src 'none'", r.headers["content-security-policy"])
                self.assertIn("style-src 'self' 'unsafe-inline'", r.headers["content-security-policy"])
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertGreaterEqual(len(r.json()["platforms"]), 2)

                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/static/styles.css").status_code, 200)
                self.assertEqual(client.get("/static/js/main.js").status_code, 200)
                for asset in (
                    "tuning.css", "room-rail.css", "room-avatar.css", "js/navigation.js",
                    "js/room-avatar.js", "js/tabs/room-rail.js", "js/tabs/tuning.js", "js/tabs/rules.js",
                    "trace.css", "monitor.css", "progress.css", "decision.css", "js/graph.js", "js/policy.js",
                    "js/decision-nodes.js", "js/tabs/decision.js",
                    "js/tabs/monitor.js", "js/tabs/feed.js", "js/tabs/progress.js", "js/tabs/messageMedia.js",
                ):
                    self.assertEqual(client.get("/static/" + asset).status_code, 200)
                ui_redir = client.get("/ui.js", follow_redirects=False)
                self.assertEqual(ui_redir.status_code, 307)
                self.assertEqual(ui_redir.headers["location"], "/static/js/main.js")

                bad_host = client.get("/api/overview", headers={"Host": "evil.com"})
                self.assertEqual(bad_host.status_code, 403)
                self.assertIn("default-src 'none'", bad_host.headers["content-security-policy"])

                no_csrf = client.post("/api/bots", json={"bot_id": "x1", "ws_url": "ws://127.0.0.1:3001"})
                self.assertEqual(no_csrf.status_code, 403)
                self.assertEqual(no_csrf.headers["x-content-type-options"], "nosniff")

                # Nested path must NOT bypass X-Relic webhook ingress matcher
                nested_bypass = client.post("/api/platforms/webhook/wh_demo/sub/events", json={})
                self.assertEqual(nested_bypass.status_code, 403)

                # Non-string field input returns clean 400 (never 500)
                bad_type = client.post(
                    "/api/bots",
                    json={"bot_id": ["not-a-str"], "ws_url": "ws://127.0.0.1:3001"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_type.status_code, 400)
                self.assertEqual(
                    client.post(
                        "/api/bots",
                        json={"bot_id": "x1", "ws_url": "ws://127.0.0.1:3001"},
                        headers={"Origin": "https://evil.example", "X-Relic": "1"},
                    ).status_code,
                    403,
                )

                # 2. Create OneBot character + test bound quick-login guard
                c = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "v_silver",
                        "name": "银手",
                        "platform": "onebot_v11",
                        "self_id": "10001",
                        "ws_url": "ws://127.0.0.1:18786",
                        "http_url": "http://127.0.0.1:18787",
                        "webui_url": "http://127.0.0.1:6199",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(c.status_code, 200)

                # Quick-login with wrong QQ is blocked!
                bad_ql = client.post(
                    "/api/bots/v_silver/napcat/quick-login",
                    json={"uin": "99999"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_ql.status_code, 400)
                good_ql = client.post(
                    "/api/bots/v_silver/napcat/quick-login",
                    json={"uin": "10001"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(good_ql.status_code, 200)

                sync = client.post("/api/bots/v_silver/groups/sync", json={}, headers=MUT_HEADERS)
                self.assertEqual(sync.status_code, 200)
                self.assertIn("888888", sync.json()["groups"])
                before = client.get("/api/bots/v_silver/state").json()
                fake_napcat.fetch_group_list.return_value = [("888888", "群名更新"), ("777777", "新增群")]
                for _ in range(2):
                    sync = client.post("/api/bots/v_silver/groups/sync", json={}, headers=MUT_HEADERS)
                    self.assertEqual(sync.json()["groups"]["888888"], "群名更新")
                    self.assertEqual(sync.json()["groups"]["777777"], "新增群")
                after = client.get("/api/bots/v_silver/state").json()
                self.assertEqual(after["rev"], before["rev"])
                self.assertEqual(after["state"], before["state"])

                # Upload sticker + save state with dry_run_in_observe
                b64 = base64.b64encode(make_png_bytes()).decode("ascii")
                up = client.post(
                    "/api/bots/v_silver/sticker/upload",
                    json={"data_base64": b64},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(up.status_code, 200)
                stk_id = up.json()["id"]
                self.assertEqual(client.get(f"/api/bots/v_silver/asset/{stk_id}").status_code, 200)

                st_resp = client.get("/api/bots/v_silver/state").json()
                new_st = dict(
                    st_resp["state"],
                    live_reply=True,
                    dry_run_in_observe=True,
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

                # Import corpus + simulate -> verifies full DecisionTrace returned & persisted!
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
                sim_json = sim.json()
                self.assertEqual(sim_json["action"]["action"], "reply")
                trace_id = sim_json["trace"]["trace_id"]

                preview = client.post(
                    "/api/bots/v_silver/simulate",
                    json={"message": "真的吗", "use_model": False, "record_trace": False},
                    headers=MUT_HEADERS,
                )
                self.assertIn("stages", preview.json()["trace"])
                traces_url = "/api/bots/v_silver/traces"
                filtered = client.get(traces_url, params={"mode": "simulate", "chat_key": "sandbox"})
                self.assertEqual([t["trace_id"] for t in filtered.json()["traces"]], [trace_id])
                for params in ({"mode": "live"}, {"chat_key": "other"}, {"outcome": "sent"}):
                    self.assertEqual(client.get(traces_url, params=params).json()["traces"], [])

                # Observability REST endpoints: traces, trace detail, events, metrics
                tr_list = client.get("/api/bots/v_silver/traces").json()["traces"]
                self.assertEqual(len(tr_list), 1)
                tr_detail = client.get(f"/api/bots/v_silver/traces/{trace_id}")
                self.assertEqual(tr_detail.status_code, 200)
                self.assertIn("recall", tr_detail.json()["trace"]["stages"])
                self.assertGreaterEqual(len(client.get("/api/bots/v_silver/events").json()["events"]), 1)
                self.assertEqual(client.get("/api/bots/v_silver/metrics").status_code, 200)

                # 3. Create Generic Webhook bot & push signed inbound webhook event WITHOUT X-Relic browser header!
                wh_create = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "wh_demo",
                        "name": "Webhook助手",
                        "platform": "generic_webhook",
                        "platform_config": {"inbound_secret": "wh-top-secret"},
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(wh_create.status_code, 200)
                wh_st = client.get("/api/bots/wh_demo/state").json()
                wh_save = client.post(
                    "/api/bots/wh_demo/save",
                    json={
                        "rev": wh_st["rev"],
                        "state": dict(wh_st["state"], enabled_groups=["chan:general"]),
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(wh_save.status_code, 200)

                ev_payload = json.dumps(
                    {
                        "self_id": "wh_acct_1",
                        "chat_type": "group",
                        "chat_id": "chan:general",
                        "chat_name": "General",
                        "message_id": "wh_m1",
                        "sender_id": "u_tom",
                        "sender_name": "Tom",
                        "text": "测试 Webhook 收到消息记录",
                    }
                ).encode("utf-8")
                now_ts = str(int(time.time()))
                sig = "sha256=" + hmac.new(
                    b"wh-top-secret", f"{now_ts}.".encode() + ev_payload, hashlib.sha256
                ).hexdigest()

                # Unsigned rejected
                self.assertEqual(
                    client.post("/api/platforms/webhook/wh_demo/events", content=ev_payload).status_code,
                    401,
                )
                # Expired timestamp rejected
                old_ts = str(int(time.time()) - 900)
                old_sig = "sha256=" + hmac.new(
                    b"wh-top-secret", f"{old_ts}.".encode() + ev_payload, hashlib.sha256
                ).hexdigest()
                self.assertEqual(
                    client.post(
                        "/api/platforms/webhook/wh_demo/events",
                        content=ev_payload,
                        headers={"X-Webhook-Timestamp": old_ts, "X-Webhook-Signature": old_sig},
                    ).status_code,
                    403,
                )
                # Valid signed accepted and recorded in observability events!
                wh_ok = client.post(
                    "/api/platforms/webhook/wh_demo/events",
                    content=ev_payload,
                    headers={"X-Webhook-Timestamp": now_ts, "X-Webhook-Signature": sig},
                )
                self.assertEqual(wh_ok.status_code, 200)
                self.assertTrue(wh_ok.json()["accepted"])
                wh_events = client.get("/api/bots/wh_demo/events").json()["events"]
                self.assertTrue(any("测试 Webhook 收到消息记录" in e["summary"] for e in wh_events))

                # API config save/test & delete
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
                self.assertEqual(
                    client.post("/api/api-config/test", json={}, headers=MUT_HEADERS).status_code,
                    200,
                )
                self.assertEqual(client.delete("/api/bots/v_silver", headers=MUT_HEADERS).status_code, 200)

    def test_optional_admin_token_auth_allows_signed_webhook_but_protects_console(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "wh_guarded",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"inbound_secret": "hook-key-123"},
            )
            app = create_app(
                reg,
                ORIGIN,
                platforms=_make_offline_platforms(),
                auto_connect=True,
                admin_token="top-secret-token",
            )
            with TestClient(app, base_url=ORIGIN) as client:
                unauth = client.get("/api/overview")
                self.assertEqual(unauth.status_code, 401)
                self.assertIn("default-src 'none'", unauth.headers["content-security-policy"])
                # Raw UTF-8 non-ASCII X-Admin-Token bytes return clean 401 (never 500 TypeError)
                non_ascii_tok = client.get(
                    "/api/overview",
                    headers=[(b"x-admin-token", "非法中文令牌🚀".encode("utf-8"))],
                )
                self.assertEqual(non_ascii_tok.status_code, 401)
                self.assertEqual(
                    client.get("/api/overview", headers={"X-Admin-Token": "top-secret-token"}).status_code,
                    200,
                )
                # External webhook using Bearer inbound_secret works without X-Admin-Token
                res = client.post(
                    "/api/platforms/webhook/wh_guarded/events",
                    json={
                        "self_id": "bot1",
                        "chat_type": "group",
                        "chat_id": "room1",
                        "message_id": "m1",
                        "sender_id": "u1",
                        "text": "hi",
                    },
                    headers={"Authorization": "Bearer hook-key-123"},
                )
                self.assertEqual(res.status_code, 200)

    def test_import_preview_apply_formats_modes_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "imp_bot",
                "导入测试",
                platform="generic_webhook",
                platform_config={"inbound_secret": "s1"},
            )
            app = create_app(reg, ORIGIN, platforms=_make_offline_platforms(), auto_connect=False)
            with TestClient(app, base_url=ORIGIN) as client:
                # Invalid format / mode rejected with clear 400
                bad_fmt = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": "你好呀", "format": "xml"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_fmt.status_code, 400)
                bad_mode = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": "你好呀", "mode": "weird"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_mode.status_code, 400)

                # Actionable parse diagnostics for CSV missing content col & invalid JSON
                bad_csv = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": "name,age\n张三,18", "format": "csv", "filename": "a.csv"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_csv.status_code, 400)
                self.assertIn("表头缺少内容列", bad_csv.json()["error"])

                bad_json = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": '{"foo": 1}', "format": "json"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(bad_json.status_code, 400)
                self.assertIn("未找到消息数组", bad_json.json()["error"])

                # Multi-speaker JSONL: pairs mode vs solo mode with target_speaker
                jsonl_text = "\n".join(
                    [
                        json.dumps({"speaker": "甲", "user_id": "101", "text": "今晚打游戏吗", "time": 1700000000}),
                        json.dumps({"speaker": "乙", "user_id": "102", "text": "必须打一把", "time": 1700000010}),
                        json.dumps({"speaker": "乙", "user_id": "102", "text": "我已经上号了", "time": 1700000020}),
                        json.dumps({"speaker": "甲", "user_id": "101", "text": "[图片]", "time": 1700000030}),
                    ]
                )
                prev_pairs = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": jsonl_text, "format": "jsonl", "mode": "pairs"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(prev_pairs.status_code, 200)
                pj = prev_pairs.json()
                self.assertEqual(pj["format"], "jsonl")
                self.assertEqual(pj["mode"], "pairs")
                self.assertEqual(pj["corpus_mode"], "pairs")
                self.assertEqual(pj["pair_count"], 1)
                self.assertEqual(pj["stats"]["filtered_total"], 1)

                # Solo mode allows extracting a single target speaker even from multi-speaker logs
                prev_solo = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={
                        "content": jsonl_text,
                        "format": "jsonl",
                        "mode": "solo",
                        "target_speaker": "qq:102",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(prev_solo.status_code, 200)
                sj = prev_solo.json()
                self.assertEqual(sj["corpus_mode"], "solo")
                self.assertEqual(sj["pair_count"], 2)
                self.assertEqual(sj["stats"]["speaker_mismatch"], 2)

                # Solo-only text in explicit pairs mode returns empty_hint guiding user to solo/auto
                solo_only = client.post(
                    "/api/bots/imp_bot/import/preview",
                    json={"content": "今天天气真好\n晚点去吃火锅", "format": "lines", "mode": "pairs"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(solo_only.status_code, 200)
                self.assertEqual(solo_only.json()["pair_count"], 0)
                self.assertIn("独立原话", solo_only.json()["empty_hint"])

                # Apply in solo mode persists entries
                applied = client.post(
                    "/api/bots/imp_bot/import/apply",
                    json={
                        "content": jsonl_text,
                        "format": "jsonl",
                        "mode": "solo",
                        "filename": "chat.jsonl",
                        "target_speaker": "qq:102",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(applied.status_code, 200)
                self.assertEqual(applied.json()["corpus_mode"], "solo")
                self.assertEqual(applied.json()["pairs_added"], 2)


class TestHarnessApi(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}, clear=True))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.reg = RegistryRepo(self.root)
        self.app = create_app(self.reg, ORIGIN, platforms=_make_offline_platforms(), admin_token="test-admin")
        self.http = self.enterContext(TestClient(self.app, base_url=ORIGIN))
        self.http.headers["X-Admin-Token"] = "test-admin"
        from tests.mock_acp import entry
        self.entry = {**entry(self.root), "session_max_turns": 7}
        self.draft = {
            "harnesses": [self.entry], "routing": {
                tier: {"backend": "acp:a", "model": model, "pool": pool}
                for tier, model, pool in (("primary", "model-a", "shared"), ("fast", "model-b", "shared"),
                                          ("backup", "model-c", "reserve"))
            },
        }

    def post(self, body, suffix=""):
        return self.http.post("/api/harness" + suffix, json=body, headers=MUT_HEADERS)

    def test_models_state_stream_and_hot_refresh(self):
        manager = self.app.state.manager
        saved = self.post(self.draft).json()
        self.assertEqual(saved["runtime"]["harnesses"][0]["status"], "offline")
        self.assertFalse((self.root / "a").exists())
        state = self.http.get("/api/models/state").json()
        self.assertEqual(state, self.http.get("/api/harness").json())
        self.assertEqual(set(state), {"config", "api", "runtime", "rooms"})
        self.assertEqual(state["rooms"], [])
        self.assertEqual(self.http.get("/api/models/stream", headers={"X-Admin-Token": ""}).status_code, 401)
        bus = manager.model_bus
        subscribe = bus.subscribe

        def finite_stream():
            queue = subscribe()
            bus.emit("session", {"session_key": "bot:room", "harness_id": "a", "state": "thinking"})
            queue.put_nowait(None)
            return queue

        with patch.object(bus, "subscribe", side_effect=finite_stream):
            stream = self.http.get("/api/models/stream")
        self.assertTrue(stream.headers["content-type"].startswith("text/event-stream"))
        frames = [json.loads(line[5:]) for line in stream.text.splitlines() if line.startswith("data:")]
        self.assertEqual([frame["type"] for frame in frames], ["snapshot", "session"])
        self.assertEqual(frames[0]["runtime"], state["runtime"])
        self.assertEqual(frames[1]["state"], "thinking")
        self.assertFalse(bus._subscribers)
        base = "/api/models/harnesses/a/"
        info = self.http.post(base + "refresh", headers=MUT_HEADERS, json={}).json()
        self.assertEqual(info["harness"]["status"], "connected")
        self.assertEqual(info["harness"]["catalog"]["defaults"]["model"], "m1")
        self.assertEqual(info["runtime"]["harnesses"][0]["pid"], info["harness"]["pid"])
        reply = self.http.post(base + "efforts", headers=MUT_HEADERS, json={"model_id": "m2"})
        self.assertEqual(reply.json(), {"model_id": "m2", "efforts": [{"id": "high", "name": "high"}]})
        self.assertEqual(self.http.post(base + "efforts", json={}, headers=MUT_HEADERS).status_code, 400)
        self.assertEqual(self.http.post("/api/models/harnesses/absent/refresh", headers=MUT_HEADERS).status_code, 404)
        self.assertEqual(self.post({"harnesses": []}).json()["runtime"]["harnesses"], [])

    def test_models_sessions_and_quota(self):
        self.post(self.draft)
        manager = self.app.state.manager
        entered = asyncio.Event()

        async def blocked():
            gateway = OpenAICompatGateway(self.reg.get_api_config, acp_pool=manager.acp_pool)
            try:
                await gateway.infer(gateway.tier_specs()[0], InferenceRequest("BLOCK", session_key="bot:room"),
                                    on_progress=lambda _: entered.set())
            finally:
                await gateway.close()

        task = self.http.portal.start_task_soon(blocked)
        self.http.portal.call(asyncio.wait_for, entered.wait(), 5)
        key = {"harness_id": "a", "session_key": "bot:room"}
        for action in ("cancel", "close"):
            url = "/api/models/sessions/" + action
            self.assertEqual(self.http.post(url, json=key, headers=MUT_HEADERS).json(), {"ok": True})
            self.assertEqual(self.http.post(url, json=key, headers=MUT_HEADERS).json(), {"ok": False})
        self.assertTrue(task.cancelled())
        for name in ("shared", "reserve"):
            self.http.portal.call(manager.quota_breaker.trip, name, 300)
        url = "/api/models/quota/reset"
        reply = self.http.post(url, json={"pool": "shared"}, headers=MUT_HEADERS).json()
        self.assertEqual([t["circuit_open"] for t in reply["runtime"]["tiers"]], [False, False, True])
        self.assertTrue(self.http.post(url, json={}, headers=MUT_HEADERS).json()["ok"])
        self.assertFalse(manager.quota_breaker.is_open("reserve")[0])
        for path in ("sessions/cancel", "sessions/close", "quota/reset", "api-models", "harnesses/a/refresh",
                     "harnesses/a/efforts"):
            self.assertEqual(self.http.post("/api/models/" + path, json={}).status_code, 403)
            self.assertEqual(self.http.post("/api/models/" + path, json=[], headers=MUT_HEADERS).status_code, 400)

    def test_models_list_protects_saved_key_and_handles_errors(self):
        self.reg.save_api_config("https://example.org/v1", "secret", "chat", "")
        url = "/api/models/api-models"
        with patch("relic.web.routers.system.fetch_openai_models", new_callable=AsyncMock) as fetch:
            for body in ({"base_url": "https://example.org:8080/v1"}, {"api_key": "other"},
                         {"base_url": "https://other.org/v1"}, {"base_url": "http://example.org/v1"}):
                self.assertEqual(self.http.post(url, headers=MUT_HEADERS, json=body).status_code, 400)
            fetch.assert_not_awaited()
            fetch.return_value = [{"id": "chat", "name": "Chat"}]
            self.assertEqual(self.http.post(url, headers=MUT_HEADERS, json={}).json(), {"models": fetch.return_value})
            fetch.assert_awaited_once_with("https://example.org/v1", "secret")
            fetch.side_effect = RuntimeError("secret")
            result = self.http.post(url, headers=MUT_HEADERS, json={})
            self.assertEqual(result.status_code, 502)
            self.assertNotIn("secret", result.text)
            fetch.side_effect = TimeoutError
            self.assertEqual(self.http.post(url, headers=MUT_HEADERS, json={}).status_code, 504)

    def test_room_board_is_scoped_and_reset_preserves_rules(self):
        self.reg.register("staff", "Staff", platform="generic_webhook")
        panel = self.app.state.manager.get_panel_cached("staff")
        rev, state = panel.state()
        state["enabled_groups"] = ["public"]
        state["group_policies"] = {"public": {"proactive_interval": 60}, "hidden": {"model_id": "secret"}}
        panel.sync_rooms([("public", "书房"), ("hidden", "隐藏群")])
        rev = panel.save(rev, state)
        draft = {**self.draft, "defaults": {"a": {"gate": "m1", "reply": "m2", "reply_effort": "high"}}}
        response = self.post(draft).json()
        self.assertEqual(response["rooms"], [{"bot_id": "staff", "bot_name": "Staff", "group_name": "书房",
                                              "chat_key": "public", "reply_mode": "corpus", "override": {}, "rev": rev}])
        config = response["config"]
        self.assertEqual(config["defaults"]["a"]["reply_effort"], "high")
        self.assertEqual(self.post({**config, "defaults": {"missing": {}}}).status_code, 400)
        self.assertEqual(self.post({**config, "defaults": {"a": {"gate": "bad\nmodel"}}}).status_code, 400)
        body = dict(bot_id="staff", chat_key="public", rev=rev, config_rev=config["rev"])
        url = "/api/models/room"

        def write(override, **fields):
            return self.http.post(url, json={**body, **fields, "override": override}, headers=MUT_HEADERS)

        self.assertEqual(write({}, chat_key="hidden").status_code, 404)
        self.assertEqual(write({"proactive_interval": 0}).status_code, 400)
        self.assertEqual(write({"model_backend": "acp:absent"}).status_code, 400)
        refresh = self.http.post("/api/models/harnesses/a/refresh", json={}, headers=MUT_HEADERS)
        self.assertEqual(refresh.status_code, 200)
        self.assertEqual(write({"model_backend": "acp:a", "gate_model_id": "foreign"}).status_code, 400)
        override = {"model_backend": "acp:a", "gate_model_id": "m2", "gate_model_effort": "high",
                    "model_id": "m1", "model_effort": "low"}
        result = write(override).json()["rooms"][0]
        self.assertEqual(result["override"], override)
        self.assertEqual(panel.snapshot("public")["chat_model_override"], override)
        self.assertEqual(write({}).status_code, 409)
        body["rev"] = result["rev"]
        updated = self.post(config).json()["config"]
        self.assertEqual(self.post(config).status_code, 409)
        self.assertEqual(write({}).status_code, 409)
        self.assertEqual(panel.snapshot("public")["chat_model_override"], override)
        self.assertEqual(write({}, config_rev=updated["rev"]).json()["rooms"][0]["override"], {})
        self.assertEqual(panel.state()[1]["group_policies"], state["group_policies"])

    def test_room_model_override_validation_and_revision(self):
        self.reg.register("test_room", "Room", platform="generic_webhook")
        base = "/api/bots/test_room/"
        data = self.http.get(base + "state").json()
        model = {"model_backend": "acp:a", "model_id": "m2", "model_effort": "high"}
        data["state"]["group_policies"] = {"chan:general": model}
        payload = {"rev": data["rev"], "state": data["state"]}
        saved = self.http.post(base + "save", json=payload, headers=MUT_HEADERS)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.http.get(base + "state").json()["state"]["group_policies"]["chan:general"], model)
        self.assertEqual(self.http.post(base + "save", json=payload, headers=MUT_HEADERS).status_code, 409)
        payload["rev"] = saved.json()["rev"]
        for bad in ({"model_backend": "acp:!!"}, {"model_id": "bad\nmodel"}, {"model_effort": "X" * 41}):
            payload["state"]["group_policies"]["chan:general"] = bad
            self.assertEqual(self.http.post(base + "save", json=payload, headers=MUT_HEADERS).status_code, 400)

    def test_disabled_env_panel_override_and_atomic_reset(self) -> None:
        initial = self.http.get("/api/harness").json()
        self.assertEqual(initial["config"]["source"], "disabled")
        self.assertEqual(initial["config"]["version"], 2)
        self.assertEqual(initial["config"]["harnesses"], [])
        self.assertEqual(initial["runtime"]["tiers"], [])
        self.assertEqual(initial["runtime"]["bot_count"], 0)
        os.environ.update(RELIC_ACP_COMMAND=sys.executable, RELIC_ACP_MODEL="from-env")
        before = self.http.get("/api/harness").json()
        self.assertEqual(before["config"]["source"], "env")
        self.assertEqual(before["runtime"]["tiers"][0]["model"], "from-env")
        path = self.root / "harness_config.json"
        with patch("relic.storage.registry_repo.os.replace", wraps=os.replace) as replace:
            saved = self.post(self.draft).json()
            self.assertEqual(replace.call_args.args[1], path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(saved["config"]["source"], "panel")
        self.assertEqual(saved["config"], RegistryRepo(self.root).get_api_config()["harness"])
        self.assertEqual(saved["api"]["harness"]["source"], "panel")
        self.assertNotIn("harnesses", self.http.get("/api/overview").json()["api"]["harness"])
        self.assertEqual([r["pool"] for r in saved["runtime"]["tiers"]], ["shared", "shared", "reserve"])
        off = self.post({"harnesses": []}).json()
        self.assertEqual(off["config"]["rev"], saved["config"]["rev"] + 1)
        self.assertEqual(off["runtime"]["tiers"], [])
        self.assertEqual(off["config"]["source"], "panel")
        reset = self.post({"reset_to_env": True}).json()
        self.assertFalse(path.exists())
        self.assertEqual(reset["config"], before["config"])
        self.assertEqual(reset["runtime"]["tiers"], before["runtime"]["tiers"])

    def test_validation_and_security_leave_previous_file_intact(self) -> None:
        self.assertEqual(self.post(self.draft).status_code, 200)
        saved = self.reg.get_harness_config()
        for field, value in (
            ("enabled", 1), ("preset", "other"), ("preset", []), ("session_mode", "warm"),
            ("command", ""), ("command", "bad\x00name"), ("session_max_turns", True),
            ("session_max_turns", 0), ("session_max_turns", 201), ("session_max_turns", 5.0),
            ("primary_model", "a" * 2000), ("backup_pool", 9), ("fast_pool", "a\nb"),
            ("args", "'"), ("args", '"'), ("args", "x" * 5000),
            ("reset_to_env", "true"), ("other", "bad"),
        ):
            with self.subTest(field=field, value=str(value)[:20]):
                self.assertEqual(self.post({**self.draft, "harnesses": [{**self.entry, field: value}]}).status_code, 400)
        self.assertEqual(self.post({"cleanup_args": "'"}, "/test").status_code, 400)
        self.assertEqual(self.reg.get_harness_config(), saved)
        self.assertEqual(self.http.get("/api/harness", headers={"X-Admin-Token": ""}).status_code, 401)
        for suffix in ("", "/test", "/reset-sessions"):
            self.assertEqual(self.http.post("/api/harness" + suffix, json={}).status_code, 403)
            self.assertEqual(self.post([], suffix).status_code, 400)
        with patch("relic.storage.registry_repo.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.reg.save_harness_config({"harnesses": []})
        self.assertEqual(self.reg.get_harness_config(), saved)
        self.assertFalse(list(self.root.glob(".harness-*")))

    def test_probe_is_isolated_and_does_not_save_or_fallback(self) -> None:
        probe = self.post(self.draft, "/test").json()
        self.assertTrue(probe["ok"], probe)
        self.assertEqual(probe["agent_info"]["name"], "Mock")
        self.assertGreaterEqual(probe["latency_ms"], 0)
        self.assertEqual(probe["resolved_binary"], sys.executable)
        self.assertEqual(self.reg.get_harness_config()["source"], "disabled")
        self.assertEqual(self.post(self.draft).status_code, 200)
        self.assertTrue(self.post({}, "/test").json()["ok"])
        missing = self.post({**self.entry, "command": str(self.root / "absent")}, "/test").json()
        self.assertFalse(missing["ok"])
        self.assertTrue(missing["error"])
        with patch("relic.providers.acp_client.AcpConnection.start", side_effect=TimeoutError):
            self.assertFalse(self.post({}, "/test").json()["ok"])
        self.assertEqual(self.post({}, "/reset-sessions").json(), {"ok": True, "closed": 0})

    def test_legacy_config_never_executes_old_commands(self) -> None:
        path = self.root / "harness_config.json"
        path.write_text(json.dumps({"enabled": True, "binary": "legacy", "rev": 7}))
        migrated = self.reg.get_harness_config()
        self.assertEqual(migrated["rev"], 7)
        self.assertEqual(migrated["version"], 2)
        self.assertEqual(migrated["harnesses"], [])
        self.assertEqual(self.post(self.draft).json()["config"]["rev"], 8)

    def test_gateway_reloads_without_api_revision_change(self) -> None:
        os.environ.update(RELIC_ACP_COMMAND=sys.executable, RELIC_ACP_MODEL="initial")
        self.reg.save_api_config("https://example.org/v1", "secret", "relay-model", "")
        gateway = OpenAICompatGateway(self.reg.get_api_config)
        self.addCleanup(self.http.portal.call, gateway.close)
        self.assertEqual(gateway.chat_model, "initial")
        saved = self.post(self.draft).json()
        self.assertNotIn("secret", json.dumps(saved))
        self.assertEqual(gateway.chat_model, "model-a")
        routes = gateway.routing_snapshot()["tiers"]
        self.assertEqual([r["tier"] for r in routes], ["primary", "fast", "backup", "relay"])
        self.assertTrue(all("client" not in r for r in routes))
        gateway.quota_breaker.trip("shared", 120, "quota")
        self.assertTrue(gateway.routing_snapshot()["tiers"][1]["circuit_open"])
        self.draft["routing"]["primary"]["model"] = "updated"
        self.post(self.draft)
        self.assertEqual(gateway.chat_model, "updated")
        self.assertFalse(gateway.routing_snapshot()["tiers"][0]["circuit_open"])
        self.post({"harnesses": []})
        self.assertEqual(gateway.chat_model, "relay-model")
        self.assertEqual(gateway.routing_snapshot()["tiers"][0]["kind"], "openai")
        self.post({"reset_to_env": True})
        self.assertEqual(gateway.chat_model, "initial")

    def test_live_workers_and_shared_circuit(self) -> None:
        self.post(self.draft)
        manager = self.app.state.manager

        async def warm(bot_id):
            await manager.start_bot(bot_id)
            gateway = manager.runtimes[bot_id].eng.gateway
            self.assertIs(gateway.acp_pool, manager.acp_pool)
            self.assertIs(gateway.quota_breaker, manager.quota_breaker)
            spec = gateway.tier_specs()[0]
            await gateway.infer(spec, InferenceRequest("测试", bot_id=bot_id, session_key=bot_id + ":room"))
            if bot_id == "bot_b":
                gateway.quota_breaker.trip(spec.pool, 300, "quota")

        for bid in ("bot_a", "bot_b"):
            self.reg.register(bid, bid, platform="generic_webhook")
            self.http.portal.call(warm, bid)
        live = self.http.get("/api/harness").json()["runtime"]
        self.assertEqual(live["bot_count"], 2)
        self.assertTrue(live["tiers"][0]["circuit_open"])
        self.assertEqual(len(live["harnesses"]), 1)
        self.assertNotIn("acp_session_id", json.dumps(live))
        self.assertEqual(len(live["active_sessions"]), 2)
        for worker in live["active_sessions"]:
            self.assertTrue(worker["alive"])
            self.assertEqual((worker["turns"], worker["max_turns"]), (1, 7))
            self.assertLessEqual(len(worker["conv_id_short"]), 8)
        self.assertEqual(self.post({}, "/reset-sessions").json(), {"ok": True, "closed": 2})
        self.assertEqual(self.http.get("/api/harness").json()["runtime"]["active_sessions"], [])
        self.assertEqual(self.post({}, "/reset-sessions").json()["closed"], 0)

    def test_napcat_restart_endpoint_guards_and_invocation(self) -> None:
        self.reg.register("wh_bot", "WebhookBot", platform="generic_webhook")
        self.reg.register(
            "qq_remote",
            "RemoteQQ",
            ws_url="ws://192.0.2.10:18786",
            platform="onebot_v11",
        )
        self.reg.register(
            "qq_local",
            "LocalQQ",
            ws_url="ws://127.0.0.1:18786",
            http_url="http://127.0.0.1:18787",
            webui_url="http://127.0.0.1:6199",
            platform="onebot_v11",
        )
        hdrs = {"X-Relic": "1"}
        # Rejects non-OneBot platform
        r_wh = self.http.post("/api/bots/wh_bot/napcat/restart", headers=hdrs, json={})
        self.assertEqual(r_wh.status_code, 400)
        # Rejects unknown bot
        r_404 = self.http.post("/api/bots/no_such_bot/napcat/restart", headers=hdrs, json={})
        self.assertEqual(r_404.status_code, 404)
        # Rejects remote NapCat host (non-loopback)
        with patch("relic.platforms.onebot.provisioning.resolve_napcat_qq_bin", return_value=sys.executable), patch(
            "relic.platforms.onebot.provisioning.shutil.which", return_value="/usr/bin/xvfb-run"
        ):
            r_remote = self.http.post("/api/bots/qq_remote/napcat/restart", headers=hdrs, json={})
            self.assertEqual(r_remote.status_code, 400)
            self.assertIn("本机", r_remote.json()["error"])
        # Invokes restart_napcat_instance for local OneBot bot and auto-binds provisioned endpoints without leaking secrets
        fake_res = {
            "ok": True,
            "bot_id": "qq_local",
            "killed_pids": [111],
            "started_pid": 222,
            "webui_port": 6201,
            "ws_port": 18786,
            "http_port": 18787,
            "webui_url": "http://127.0.0.1:6201",
            "webui_token": "secret-wui-tok",
            "ws_url": "ws://127.0.0.1:18786",
            "http_url": "http://127.0.0.1:18787",
            "access_token": "secret-ob-tok",
        }
        with patch("relic.web.routers.platform_ops.restart_napcat_instance", return_value=fake_res) as mocked:
            r_ok = self.http.post("/api/bots/qq_local/napcat/restart", headers=hdrs, json={})
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertNotIn("webui_token", body)
            self.assertNotIn("access_token", body)
            self.assertEqual(body["started_pid"], 222)
            mocked.assert_called_once()
        updated = self.reg.get("qq_local")
        assert updated is not None
        self.assertEqual(updated["webui_url"], "http://127.0.0.1:6201")
        self.assertEqual(updated["webui_token"], "secret-wui-tok")
        self.assertEqual(updated["access_token"], "secret-ob-tok")
