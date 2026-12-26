"""Event feed pagination remains stable while new logs arrive."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from relic.domain.trace import EventLogEntry
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import ORIGIN


class TestEventPagination(unittest.TestCase):
    url = "/api/bots/bot/events"

    def setUp(self) -> None:
        reg = RegistryRepo(Path(self.enterContext(tempfile.TemporaryDirectory())))
        reg.register("bot", "Bot", platform="generic_webhook")
        app = create_app(reg, ORIGIN, auto_connect=False, admin_token="test-admin")
        self.http = self.enterContext(TestClient(app, base_url=ORIGIN))
        self.http.headers["X-Admin-Token"] = "test-admin"
        self.obs = app.state.manager.get_observability_repo("bot")

    def event_ids(self, **params: str | int) -> list[int]:
        response = self.http.get(self.url, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(set(data), {"events"})
        return [event["id"] for event in data["events"]]

    def test_new_events_do_not_shift_older_pages(self) -> None:
        ids = [self.obs.log_event(EventLogEntry("received", str(i))) for i in range(43)]
        ids.reverse()
        first = self.event_ids(limit=21)
        self.assertEqual(first, ids[:21])
        newest = self.obs.log_event(EventLogEntry("received", "new"))
        self.assertEqual(self.event_ids(limit=1), [newest])
        # The extra row indicates more history and must reappear on the next page.
        second = self.event_ids(limit=21, before_id=first[19])
        self.assertEqual(second, ids[20:41])
        last = self.event_ids(limit=21, before_id=second[19])
        self.assertEqual(last, ids[40:])
        self.assertEqual(self.event_ids(limit=21, before_id=last[-1]), [])

    def test_cursor_and_filters_are_applied_before_limit(self) -> None:
        log = self.obs.log_event
        oldest = log(EventLogEntry("received", "match", chat_key="a"))
        middle = log(EventLogEntry("received", "hello", chat_key="a", sender_name="match"))
        log(EventLogEntry("received", "hello", chat_key="a"))
        log(EventLogEntry("sent", "match", chat_key="a"))
        log(EventLogEntry("received", "match", chat_key="b"))
        newest = log(EventLogEntry("received", "hello", chat_key="a", chat_name="match"))
        filters = dict(kind="received", chat_key="a", q="match")
        self.assertEqual(self.event_ids(limit=1, **filters), [newest])
        self.assertEqual(self.event_ids(limit=1, before_id=newest, **filters), [middle])
        self.assertEqual(self.event_ids(before_id=middle, **filters), [oldest])

    def test_cursor_bounds(self) -> None:
        event_id = self.obs.log_event(EventLogEntry("received", "one"))
        self.assertEqual(self.event_ids(before_id=2**63 - 1), [event_id])
        self.assertEqual(self.event_ids(before_id=1), [])
        for bad in ("", "x", "1.5", -1, 0, 2**63):
            with self.subTest(before_id=bad):
                response = self.http.get(self.url, params={"before_id": bad})
                self.assertEqual(response.status_code, 422, response.text)
