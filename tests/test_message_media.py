"""Per-message QQ previews use exact stored attachments and never expose CDN links."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from PIL import Image

from relic.domain.trace import DecisionTrace, EventLogEntry
from relic.platforms.onebot.sender import OneBotSender
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import ORIGIN, make_png_bytes


class TestMessageMedia(unittest.TestCase):
    def setUp(self) -> None:
        reg = RegistryRepo(Path(self.enterContext(tempfile.TemporaryDirectory())))
        reg.register("bot", "QQ", ws_url="ws://127.0.0.1:18786", platform="onebot_v11")
        reg.register("other", "QQ 2", ws_url="ws://127.0.0.1:18787", platform="onebot_v11")
        reg.register("wh", "Webhook", platform="generic_webhook")
        app = create_app(reg, ORIGIN, auto_connect=False, admin_token="test-admin")
        self.http = self.enterContext(TestClient(app, base_url=ORIGIN))
        self.http.headers["X-Admin-Token"] = "test-admin"
        self.manager = app.state.manager
        self.obs = self.manager.get_observability_repo("bot")
        self.store = self.obs._chat_repo
        self.store.add("10", "12345", "甲", "[图片][表情包]")
        self.files = [("image", "https://a.qpic.cn/img?secret=123"), ("sticker", "https://a.qpic.cn/2")]
        self.store.add_media("12345", "10", self.files)
        self.url = "/api/bots/bot/message-image?chat_key=12345&mid=10"

    def test_sender_avatar_is_qq_only_bounded_and_requires_auth(self) -> None:
        url = "/api/bots/bot/platform/avatar/12345"
        with patch.object(OneBotSender, "download_url", return_value=make_png_bytes()) as get:
            self.assertEqual(self.http.get(url, headers={"X-Admin-Token": ""}).status_code, 401)
            for path in (url + "a", url.replace("/bot/", "/wh/"), url.replace("/bot/", "/unknown/")):
                self.assertEqual(self.http.get(path).status_code, 404)
            get.assert_not_awaited()
            avatar = self.http.get(url)
            self.assertEqual(avatar.status_code, 200)
            self.assertEqual(avatar.headers["content-type"], "image/jpeg")
            get.assert_awaited_once_with("https://q1.qlogo.cn/g?b=qq&nk=12345&s=100", max_bytes=256 * 1024)
            get.return_value = b"not an image"
            self.assertEqual(self.http.get(url).status_code, 404)

    def test_group_avatar_only_for_known_qq_groups_of_the_selected_role(self) -> None:
        url = "/api/bots/bot/platform/group-avatar/12345"
        self.manager.get_panel_cached("wh").sync_rooms([("12345", "Webhook")])
        with patch.object(OneBotSender, "download_url") as get:
            self.assertEqual(self.http.get(url).status_code, 404)
            self.manager.get_panel_cached("bot").sync_rooms([("12345", "示例群"), ("01234", "非法群号")])
            self.assertEqual(self.http.get(url, headers={"X-Admin-Token": ""}).status_code, 401)
            for path in (
                url.replace("/bot/", "/wh/"), url.replace("/bot/", "/other/"),
                url.replace("/bot/", "/unknown/"), url.replace("12345", "01234"),
                url.replace("12345", "private:12345"), url + "a",
            ):
                self.assertEqual(self.http.get(path).status_code, 404)
            get.assert_not_awaited()
            raw = io.BytesIO()
            Image.new("RGB", (300, 300)).save(raw, format="PNG")
            get.return_value = raw.getvalue()
            res = self.http.get(url)
            get.assert_awaited_once_with("https://p.qlogo.cn/gh/12345/12345/100", max_bytes=256 * 1024)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers["content-type"], "image/jpeg")
            self.assertEqual(res.headers["cache-control"], "no-store")
            self.assertIn("img-src 'self' data:", res.headers["content-security-policy"])
            with Image.open(io.BytesIO(res.content)) as img:
                self.assertEqual(img.format, "JPEG")
                self.assertEqual(img.size, (100, 100))
            get.return_value = b"not an image"
            self.assertEqual(self.http.get(url).status_code, 404)
            get.side_effect = TimeoutError("upstream URL")
            failure = self.http.get(url)
            self.assertEqual(failure.status_code, 404)
            self.assertNotIn("upstream", failure.text)

    def test_media_is_detected_without_parsing_truncated_message_text(self) -> None:
        for chat in ("12345", "private:12345"):
            self.obs.log_event(EventLogEntry("received", "caption", chat_key=chat, message_id="10"))
            self.obs.save_trace(DecisionTrace(
                trace_id=chat, bot_id="bot", platform="onebot_v11", chat_key=chat, trigger_mid="10",
            ))
            event = self.obs.list_events(chat_key=chat)[0]
            trace = self.obs.get_trace(chat)
            self.assertEqual(event["has_media"], chat == "12345")
            self.assertEqual(trace["has_media"], chat == "12345")
            self.assertNotIn("secret", str((event, trace)))

    def test_offline_preview_resizes_and_selects_exact_attachment(self) -> None:
        raw = io.BytesIO()
        Image.new("RGB", (2400, 1200)).save(raw, format="PNG")
        with patch.object(OneBotSender, "download_url", return_value=raw.getvalue()) as get:
            res = self.http.get(self.url + "&index=1")
            self.assertEqual(res.status_code, 200, res.content[:100])
            self.assertEqual(res.headers["content-type"], "image/jpeg")
            self.assertEqual(res.headers["x-image-count"], "2")
            self.assertEqual(res.headers["cache-control"], "no-store")
            with Image.open(io.BytesIO(res.content)) as img:
                self.assertEqual(img.format, "JPEG")
                self.assertEqual(img.size, (1600, 800))
            self.assertEqual(get.await_args.args[0], self.files[1][1])
            get.assert_awaited_once()

    def test_no_cross_chat_bot_or_nearby_message_fallback(self) -> None:
        self.store.add("11", "12345", "甲", "看图")
        with patch.object(OneBotSender, "download_url") as get:
            self.assertEqual(self.http.get(self.url, headers={"X-Admin-Token": ""}).status_code, 401)
            for path in (
                self.url.replace("12345", "private:12345"),
                self.url.replace("mid=10", "mid=11"),
                self.url.replace("/bot/", "/other/"),
                self.url.replace("/bot/", "/wh/"),
                self.url + "&index=-1",
                self.url + "&index=2",
            ):
                self.assertEqual(self.http.get(path).status_code, 404)
            get.assert_not_awaited()

    def test_invalid_or_blocked_source_is_not_exposed(self) -> None:
        with patch.object(OneBotSender, "download_url", return_value=b"expired"):
            res = self.http.get(self.url)
            self.assertEqual(res.status_code, 404)
            self.assertEqual(res.headers["x-image-count"], "2")
            self.assertNotIn("secret", res.text)
        self.store.add("12", "12345", "甲", "[图片]")
        self.store.add_media("12345", "12", [("image", "file:///private/photo.jpg")])
        self.assertEqual(self.http.get(self.url.replace("mid=10", "mid=12")).status_code, 404)

    def test_expired_ref_refresh_checks_conversation_and_keeps_storage_read_only(self) -> None:
        msg = {
            "message_type": "group", "group_id": 12345, "message_id": 10,
            "message": [
                {"type": "image", "data": {"url": "https://a.qpic.cn/fresh"}},
                {"type": "image", "data": {"url": "https://a.qpic.cn/2", "subType": 1}},
            ],
        }
        bridge = SimpleNamespace(connected=True, call_api=AsyncMock(return_value=msg))
        sender = OneBotSender(bridge, ".")
        rt = SimpleNamespace(bridge=bridge, sender=sender, obs=self.obs)
        with patch.dict(self.manager.runtimes, bot=rt), patch.object(
            sender, "download", side_effect=[b"expired", make_png_bytes(), b"expired"],
        ) as get:
            self.assertEqual(self.http.get(self.url).status_code, 200)
            bridge.call_api.assert_awaited_once_with("get_msg", {"message_id": 10}, timeout=5)
            self.assertEqual(get.await_args.args, ("10", "image", "https://a.qpic.cn/fresh"))
            self.assertEqual(self.store.media_for("12345", "10", None, ""), ("10", self.files))
            msg["group_id"] = 54321
            self.assertEqual(self.http.get(self.url).status_code, 404)
            self.assertEqual(get.await_count, 3)
