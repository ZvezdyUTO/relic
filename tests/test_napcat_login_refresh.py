"""NapCat login transitions from WebUI probing to the verified OneBot runtime."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from fastapi.testclient import TestClient

from relic.platforms.onebot import NapCatWebUIClient, OneBotBridge
from relic.runtime.manager import BotManager
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app


class TestReconnectWake(unittest.IsolatedAsyncioTestCase):
    async def test_nudge_interrupts_maximum_backoff_and_resets_it(self) -> None:
        bridge = OneBotBridge("ws://127.0.0.1:9")
        max_backoff = asyncio.Event()
        retry_backoff = asyncio.Event()
        attempted_backoffs = []
        wait_for_reconnect = bridge._wait_for_reconnect

        async def observe_backoff(delay: float) -> None:
            attempted_backoffs.append(delay)
            if delay == 30.0:
                max_backoff.set()
            elif max_backoff.is_set():
                retry_backoff.set()
            else:
                return
            await wait_for_reconnect(delay)

        with (
            patch("relic.platforms.onebot.bridge._SameOriginWSConnect", side_effect=ConnectionError),
            patch.object(bridge, "_wait_for_reconnect", side_effect=observe_backoff),
        ):
            task = asyncio.create_task(bridge.run())
            try:
                async with asyncio.timeout(5):
                    await max_backoff.wait()
                    bridge.nudge_reconnect()
                    await retry_backoff.wait()
                    self.assertEqual(attempted_backoffs[-2:], [30.0, 1.5])
                    self.assertFalse(bridge._wake.is_set())
                    bridge.stop()
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        bridge.nudge_reconnect()
        self.assertFalse(bridge._wake.is_set())


class TestLoginProbe(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_qr_skips_http_and_fetches_qr_and_accounts_concurrently(self) -> None:
        client = NapCatWebUIClient()
        accounts_started = asyncio.Event()

        async def webui(_url, _token, action):
            if action == "QQLogin/CheckLoginStatus":
                return {"loginPhase": "waiting_qrcode"}
            if action == "QQLogin/GetQQLoginQrcode":
                await accounts_started.wait()
                return {"qrcode": "https://example.org/login"}
            self.assertEqual(action, "QQLogin/GetQuickLoginListNew")
            accounts_started.set()
            return [{"uin": "12345", "nickName": "QQ"}]

        with (
            patch.object(client, "_webui_post", side_effect=webui),
            patch.object(client, "_onebot_call") as onebot,
            self.subTest("waiting for QR"),
        ):
            async with asyncio.timeout(5):
                result = await client.probe_status(webui_url="http://webui", http_url="http://onebot")
            onebot.assert_not_awaited()
            self.assertEqual(result["login_phase"], "waiting_qrcode")
            self.assertEqual(result["state"], "waiting_qr")
            self.assertTrue(result["has_qrcode"])
            self.assertEqual(result["quick_accounts"], [{"uin": "12345", "nickName": "QQ"}])

    async def test_online_webui_precedes_http_and_preserves_online_state(self) -> None:
        client = NapCatWebUIClient()
        webui_checked = asyncio.Event()

        async def webui(_url, _token, action):
            self.assertEqual(action, "QQLogin/CheckLoginStatus")
            webui_checked.set()
            return {"isLogin": True, "loginPhase": "ready"}

        async def onebot(_url, _token, action, *, timeout):
            self.assertTrue(webui_checked.is_set())
            self.assertEqual(timeout, 2.5)
            if action == "get_status":
                return {"online": False}
            self.assertEqual(action, "get_login_info")
            return {"user_id": 12345, "nickname": "QQ"}

        with patch.object(client, "_webui_post", side_effect=webui), patch.object(
            client, "_onebot_call", side_effect=onebot,
        ):
            result = await client.probe_status(webui_url="http://webui", http_url="http://onebot")
        self.assertTrue(result["online"])
        self.assertEqual(result["state"], "online")
        self.assertEqual(result["login_phase"], "ready")
        self.assertEqual((result["uin"], result["nickname"]), ("12345", "QQ"))

    async def test_qr_refresh_probes_immediately_and_retries_only_missing_codes(self) -> None:
        client = NapCatWebUIClient()
        pending = {"can_login": True, "has_qrcode": False, "online": False}
        ready = {**pending, "has_qrcode": True}
        with (
            patch.object(client, "_webui_post") as webui,
            patch.object(client, "probe_status", side_effect=[ready, pending, pending, ready]) as probe,
            patch("relic.platforms.onebot.webui.asyncio.sleep", new_callable=AsyncMock) as delay,
        ):
            self.assertEqual(await client.refresh_qrcode(webui_url="http://webui"), ready)
            webui.assert_awaited_once_with("http://webui", "", "QQLogin/RefreshQRcode")
            probe.assert_awaited_once()
            delay.assert_not_awaited()
            self.assertEqual(await client.refresh_qrcode(webui_url="http://webui"), ready)
            self.assertEqual(probe.await_count, 4)
            self.assertEqual(delay.await_args_list, [call(0.2), call(0.2)])


class TestPlatformStatus(unittest.TestCase):
    def test_gateway_online_and_successful_quick_login_nudge_the_disconnected_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("qq", "QQ", self_id="12345", ws_url="ws://127.0.0.1:9")
            reg.set_active("qq", True, "连接中")
            napcat = SimpleNamespace(
                probe_status=AsyncMock(return_value={"online": True}),
                quick_login=AsyncMock(return_value={"ok": True, "uin": "12345"}),
            )
            app = create_app(reg, "http://testserver", napcat_client=napcat, auto_connect=False)
            with TestClient(app) as client, patch.object(app.state.manager, "nudge_bridge_reconnect") as nudge:
                response = client.get("/api/bots/qq/platform/status")
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["online"])
                self.assertFalse(response.json()["runtime_connected"])
                self.assertFalse(response.json()["runtime_online"])
                nudge.assert_called_once_with("qq")

                nudge.reset_mock()
                response = client.post("/api/bots/qq/napcat/quick-login", headers={"X-Relic": "1"},
                                       json={"uin": "12345"})
                self.assertEqual(response.status_code, 200)
                nudge.assert_called_once_with("qq")


class TestRuntimeStatusEvents(unittest.IsolatedAsyncioTestCase):
    async def test_verified_identity_and_online_changes_reach_bus_once(self) -> None:
        async def idle(_bridge):
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as td, patch.object(OneBotBridge, "run", idle):
            reg = RegistryRepo(Path(td))
            reg.register("qq", "QQ", ws_url="ws://127.0.0.1:9")
            manager = BotManager(reg)
            try:
                await manager.start_bot("qq")
                rt = manager.runtimes["qq"]
                bridge = rt.bridge
                self.assertIsInstance(bridge, OneBotBridge)
                self.assertTrue(manager.nudge_bridge_reconnect(" QQ "))
                self.assertTrue(bridge._wake.is_set())
                bridge._wake.clear()
                bridge._ws = SimpleNamespace(close=AsyncMock())
                self.assertFalse(manager.nudge_bridge_reconnect("qq"))
                bridge.nudge_reconnect()
                self.assertFalse(bridge._wake.is_set())
                events = manager.obs_hub.bus_for("qq").subscribe()
                self.assertTrue(await bridge.verify_connection(AsyncMock(return_value={"user_id": 12345})))
                verified = events.get_nowait()
                self.assertEqual(verified["type"], "platform_status")
                self.assertEqual(verified["status"], "已验证")
                self.assertEqual(verified["self_id"], "12345")

                def heartbeat(online):
                    bridge.on_event({
                        "post_type": "meta_event", "meta_event_type": "heartbeat",
                        "self_id": 12345, "status": {"online": online},
                    })

                with (
                    patch.object(bridge, "initial_online", return_value=True),
                    patch.object(rt.sender, "get_group_list", return_value=[]),
                    patch.object(rt.bot, "schedule_history_backfill"),
                ):
                    await bridge.on_connected()
                    for online in (True, False, True):
                        heartbeat(online)
                        heartbeat(online)
                        event = events.get_nowait()
                        self.assertEqual(event["type"], "platform_status")
                        self.assertEqual(event["status"], "已连接")
                        self.assertIs(event["online"], online)
                        self.assertTrue(events.empty())
            finally:
                await manager.stop_all()
