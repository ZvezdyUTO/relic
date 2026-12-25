"""Tests for modular FastAPI web control plane, security gates, webhook ingress, and observability endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from relic.platforms.onebot.driver import OneBotV11Driver
from relic.platforms.onebot.sender import OneBotSender
from relic.platforms.registry import PlatformRegistry
from relic.platforms.webhook.driver import GenericWebhookDriver, PassiveWebhookConnection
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
                for asset in ("trace.css", "js/graph.js", "js/policy.js", "js/tabs/monitor.js"):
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
