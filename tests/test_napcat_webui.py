"""NapCat login status and QR transitions without contacting a real gateway."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from relic.platforms.onebot.webui import NapCatWebUIClient


class TestNapCatWebUI(unittest.IsolatedAsyncioTestCase):
    async def test_offline_overrides_ready_and_stale_online_probe(self) -> None:
        for is_login, phase in ((True, "ready"), (False, "ready"), (False, "waiting_qrcode")):
            with self.subTest(is_login=is_login, phase=phase):
                client = NapCatWebUIClient()
                status = {
                    "isLogin": is_login, "isOffline": True, "loginPhase": phase,
                    "qrcodeurl": "https://example.org/old",
                }
                with (
                    patch.object(client, "_webui_post", return_value=status) as web,
                    patch.object(client, "_onebot_call", side_effect=[{"online": True}, {"user_id": 10001}]),
                    patch("relic.platforms.onebot.webui.render_qr_data_uri") as render,
                ):
                    result = await client.probe_status(webui_url="http://webui", http_url="http://onebot")
                web.assert_awaited_once_with("http://webui", "", "QQLogin/CheckLoginStatus")
                render.assert_not_called()
                self.assertTrue(result["webui_ok"])
                self.assertFalse(result["online"])
                self.assertEqual(result["state"], "offline")
                self.assertIn("离线", result["login_error"])
                self.assertFalse(result["has_qrcode"])
                self.assertFalse(result["can_login"])
                self.assertEqual(result["qrcode_data_uri"], "")
                self.assertEqual(result["quick_accounts"], [])

    async def test_login_in_progress_never_fetches_or_renders_a_qr(self) -> None:
        for phase in ("initializing", "waiting_confirm", "reconnecting", "ready", "unknown_phase"):
            with self.subTest(phase=phase):
                client = NapCatWebUIClient()
                status = {"isLogin": False, "loginPhase": phase, "qrcodeurl": "old"}
                with patch.object(client, "_webui_post", return_value=status) as web:
                    result = await client.probe_status(webui_url="http://webui")
                self.assertEqual(web.await_count, 1)
                self.assertEqual(result["state"], "offline")
                self.assertFalse(result["can_login"])
                self.assertEqual(result["qrcode_data_uri"], "")
                self.assertEqual(result["quick_accounts"], [])

    async def test_only_qr_phase_or_legacy_webui_can_offer_login(self) -> None:
        for fields in ({"loginPhase": "waiting_qrcode"}, {}):
            with self.subTest(fields=fields):
                client = NapCatWebUIClient()
                status = {**fields, "isLogin": False, "qrcodeurl": "https://example.org/valid"}
                accounts = [{"uin": "10001", "nickName": "Test"}]
                with patch.object(client, "_webui_post", side_effect=[status, accounts]) as web:
                    result = await client.probe_status(webui_url="http://webui")
                self.assertEqual(web.await_count, 2)
                self.assertEqual(result["state"], "waiting_qr")
                self.assertTrue(result["can_login"])
                self.assertTrue(result["has_qrcode"])
                self.assertTrue(result["qrcode_data_uri"].startswith("data:image/svg+xml;base64,"))
                self.assertEqual(result["quick_accounts"], accounts)

    async def test_waiting_login_fetches_missing_code_then_clears_on_login(self) -> None:
        client = NapCatWebUIClient()
        responses = [
            {"loginPhase": "waiting_qrcode"}, {"qrcode": "https://example.org/new"}, [],
            {"isLogin": True, "isOffline": False, "loginPhase": "ready", "qrcodeurl": "old"},
        ]
        with patch.object(client, "_webui_post", new=AsyncMock(side_effect=responses)) as web:
            first = await client.probe_status(webui_url="http://webui")
            second = await client.probe_status(webui_url="http://webui")
        self.assertEqual(web.await_args_list[1].args[-1], "QQLogin/GetQQLoginQrcode")
        self.assertEqual(first["state"], "waiting_qr")
        self.assertTrue(second["online"])
        self.assertFalse(second["can_login"])
        self.assertFalse(second["has_qrcode"])
        self.assertEqual(second["qrcode_data_uri"], "")
