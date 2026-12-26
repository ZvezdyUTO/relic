"""Exercise hot scheduling, event filters and trace correlation through the control plane."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from relic.domain.events import IncomingEvent
from relic.domain.pipeline import CriticReport, DraftDecision
from relic.storage.chat_state_repo import TZ
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import MUT_HEADERS, ORIGIN


class TestBatchWeb(unittest.TestCase):
    def test_save_rearms_existing_batch_and_exposes_direct_batch_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app = create_app(RegistryRepo(Path(td)), ORIGIN)
            with TestClient(app, base_url=ORIGIN) as client:
                created = client.post("/api/bots", headers=MUT_HEADERS, json={
                    "bot_id": "batch_test", "name": "小助手", "platform": "generic_webhook",
                    "self_id": "account", "platform_config": {"inbound_secret": "test-only"},
                })
                self.assertEqual(created.status_code, 200, created.text)
                base = "/api/bots/batch_test"
                bot = app.state.manager.runtimes["batch_test"].bot
                chat = "chan:general"
                room = bot.rooms[chat]
                state = client.get(base + "/state").json()
                settings = state["state"]
                settings.update(enabled_groups=[chat], live_reply=False, dry_run_in_observe=True, quiet_hours=[0, 0])

                def save(interval, status=200):
                    settings["proactive_interval"] = interval
                    response = client.post(base + "/save", headers=MUT_HEADERS, json={
                        "rev": state["rev"], "state": settings,
                    })
                    self.assertEqual(response.status_code, status, response.text)
                    if status == 200:
                        state["rev"] = response.json()["rev"]

                def pending():
                    return client.get(base + "/metrics").json()["runtime"]["pending_rooms"]

                async def receive(mid, direct=False):
                    self.assertTrue(bot.receive(IncomingEvent(
                        platform="generic_webhook", self_id="account", chat_type="group",
                        chat_id=chat, chat_key=chat, message_id=mid, sender_id="user",
                        sender_name="群友", text="消息" + mid, mentioned_bot=direct,
                    )))
                    if direct:
                        async with asyncio.timeout(3):
                            await asyncio.gather(*bot.jobs, return_exceptions=True)

                save(604800)
                client.portal.call(receive, "1")
                client.portal.call(receive, "2")
                initial = room.proactive_timer_task
                first, = pending()
                self.assertEqual(first["pending_count"], 2)
                self.assertEqual(first["trigger_at"], room.proactive_batch_start_ts + 604800)
                save(604801, 400)
                self.assertIs(room.proactive_timer_task, initial)
                save(90)
                changed, = pending()
                self.assertIsNot(room.proactive_timer_task, initial)
                self.assertEqual(changed["trigger_at"], room.proactive_batch_start_ts + 90)
                self.assertEqual(changed["interval_sec"], 90)
                self.assertEqual(changed["pending_count"], 2)
                self.assertTrue(0 < changed["remaining_sec"] <= 90)
                self.assertIn("消息2", changed["preview"])
                settings["group_policies"] = {chat: {"proactive_interval": 120}}
                save(90)
                self.assertEqual(pending()[0]["trigger_at"], room.proactive_batch_start_ts + 120)

                decide = AsyncMock(return_value=(
                    {"action": "silent"}, DraftDecision(action="silent"), CriticReport(),
                ))
                with patch.object(bot.engine, "decide_full_corpus", decide), patch(
                    "relic.runtime.bot_engine.DIRECT_DELAY", 0
                ):
                    client.portal.call(receive, "3", True)
                decide.assert_awaited_once()
                self.assertEqual(pending(), [])
                event, = client.get(base + "/events?kind=batch").json()["events"]
                self.assertEqual(event["kind"], "batch")
                self.assertEqual(event["detail"]["count"], 3)
                trace = client.get(base + "/traces/" + event["trace_id"]).json()["trace"]
                self.assertEqual(trace["stages"]["batch"], event["detail"])
                self.assertEqual(trace["mode"], "observe_dry_run")

                settings["group_policies"] = {}
                for key, off, on in (("enabled_groups", [], [chat]), ("dry_run_in_observe", False, True),
                                     ("proactive_interval", 0, 90)):
                    with self.subTest(setting=key):
                        save(90)
                        client.portal.call(receive, key)
                        self.assertEqual(len(pending()), 1)
                        settings[key] = off
                        save(settings["proactive_interval"])
                        self.assertEqual(pending(), [])
                        self.assertIsNone(room.proactive_timer_task)
                        self.assertEqual(room.proactive_batch_count, 0)
                        settings[key] = on

                for rule in ("hourly_chat_turns", "quiet_hours"):
                    with self.subTest(rule=rule):
                        settings["reply_policy"]["hourly_chat_turns"] = 2
                        save(90)
                        client.portal.call(receive, rule)
                        current, = pending()
                        if rule == "hourly_chat_turns":
                            bot.store.record_rate_event(chat, "direct_turn", ts=room.proactive_batch_start_ts)
                            settings["reply_policy"]["hourly_chat_turns"] = 1
                        else:
                            hour = datetime.fromtimestamp(current["trigger_at"], TZ).hour
                            settings["quiet_hours"] = [(hour + 1) % 24, (hour + 2) % 24]
                        save(90)
                        self.assertEqual(pending(), [])
                        self.assertIsNone(room.proactive_timer_task)
                        self.assertEqual(room.proactive_batch_count, 0)
                        self.assertIsNotNone(bot.store.parent(chat, rule))
                self.assertEqual(len(client.get(base + "/events?kind=batch").json()["events"]), 1)
                self.assertEqual(client.get(base + "/events?kind=skip").json()["events"], [])
