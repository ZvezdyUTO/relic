"""Native quick-login ownership and guarded recovery, without starting a QQ process."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from relic.platforms.onebot import NapCatWebUIClient, OneBotBridge
from relic.platforms.onebot.login import login_policy
from relic.platforms.onebot.provisioning import instance_paths
from relic.runtime.manager import BotManager
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app


class TestRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.reg = RegistryRepo(Path(tmp))
        self.client = NapCatWebUIClient()
        self.post = self.enterContext(patch.object(self.client, "_webui_post", new_callable=AsyncMock))
        self.register("main", 6200, "12345")

    def register(self, bid, port, auto):
        self.reg.register(bid, bid, self_id="12345", ws_url=f"ws://127.0.0.1:{port+100}",
                          webui_url=f"http://127.0.0.1:{port}", webui_token="sample")
        cfg = instance_paths(bid, self.reg.folder)[3]
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "webui.json").write_text(json.dumps({
            "autoLoginAccount": auto, "token": "sample", "host": "127.0.0.1", "port": port,
        }))

    async def start(self):
        async def idle(bridge):
            await asyncio.Event().wait()
        self.enterContext(patch.object(OneBotBridge, "run", idle))
        manager = BotManager(self.reg, self.client)
        self.addAsyncCleanup(manager.stop_all)
        await manager.start_bot("main")
        rt = manager.runtimes["main"]
        rt.bridge._ws = SimpleNamespace(close=AsyncMock())
        self.rt = rt
        self.manager = manager

    def heartbeat(self, online):
        self.rt.bridge.on_event({"post_type": "meta_event", "meta_event_type": "heartbeat",
                                 "self_id": 12345, "status": {"online": online}})

    async def trigger(self):
        self.heartbeat(False)
        self.rt.offline_since -= 91
        self.heartbeat(False)
        self.heartbeat(False)
        await asyncio.gather(*self.rt.bot.bg_jobs)

    async def test_only_sustained_confirmed_offline_restarts_and_limits_retries(self):
        await self.start()
        self.heartbeat(False)
        self.heartbeat(False)
        self.assertFalse(self.rt.recovery_pending)
        self.post.side_effect = ["12345", {"isLogin": False, "isOffline": True, "loginPhase": "ready"}, {}]
        await self.trigger()
        self.assertEqual([c.args[2] for c in self.post.await_args_list],
                         ["QQLogin/GetQuickLoginQQ", "QQLogin/CheckLoginStatus", "QQLogin/RestartNapCat"])
        self.heartbeat(False)
        self.assertFalse(self.rt.recovery_pending)
        self.assertEqual(self.post.await_count, 3)

    async def test_online_heartbeat_during_probe_prevents_restart(self):
        await self.start()
        async def probe(*args):
            if args[2] == "QQLogin/GetQuickLoginQQ":
                return "12345"
            self.heartbeat(True)
            return {"isLogin": False, "isOffline": True, "loginPhase": "ready"}
        self.post.side_effect = probe
        with patch.object(self.rt.bot, "schedule_history_backfill"):
            await self.trigger()
        self.assertEqual(self.post.await_count, 2)
        self.assertIsNone(self.rt.offline_since)

    async def test_matching_native_target_and_explicit_offline_phase_required(self):
        for target, status in (
            ("", {}), ("67890", {}), ("12345", {"isOffline": False, "loginPhase": "ready"}),
            ("12345", {"isLogin": False, "isOffline": True, "loginPhase": "waiting_qrcode"}),
            ("12345", {"isLogin": False, "isOffline": True, "loginPhase": "reconnecting"}),
        ):
            self.post.side_effect = [target, status]
            self.assertFalse(await self.client.stalled_login("local", "sample", "12345"))

    async def test_local_only_and_disabled_or_conflicting_instances_cannot_recover(self):
        entry = self.reg.get("main")
        self.assertTrue(login_policy(self.reg, entry).auto)
        for field, value in (("webui_url", "http://example.org:6200"), ("webui_token", "other")):
            self.assertFalse(login_policy(self.reg, {**entry, field: value}).auto)
        self.register("other", 6210, "12345")
        self.assertTrue(login_policy(self.reg, entry).blocked)
        await self.start()
        await self.trigger()
        self.post.assert_not_awaited()
        self.register("main", 6200, "")
        self.assertFalse(login_policy(self.reg, entry).auto)
        self.assertTrue(login_policy(self.reg, self.reg.get("other")).auto)

    def test_secondary_role_cannot_offer_a_qr_or_take_over_via_console(self):
        self.register("other", 6210, "")
        app = create_app(self.reg, "http://testserver", napcat_client=self.client, auto_connect=False)
        with TestClient(app) as http, patch.object(self.client, "probe_status", return_value={
            "state": "waiting_qr", "has_qrcode": True, "qrcode_data_uri": "old", "quick_accounts": [{}],
        }):
            base = "/api/bots/other/napcat/"
            data = http.get(base + "status").json()
            self.assertFalse(data["can_login"])
            self.assertEqual(data["qrcode_data_uri"], "")
            self.assertEqual(data["quick_accounts"], [])
            for action in ("quick-login", "refresh-qr", "restart"):
                r = http.post(base + action, json={"uin": "12345"}, headers={"X-Relic": "1"})
                self.assertEqual(r.status_code, 409)
            self.post.assert_not_awaited()
