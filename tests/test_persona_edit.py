"""Manual persona edits use the same role-local profile and mirror as distillation."""

from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fastapi.testclient import TestClient

from relic.storage.panel import CharacterPanel
from relic.storage.persona_repo import PersonaConflict
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app
from tests.helpers import MUT_HEADERS, ORIGIN


class TestPersonaEdit(unittest.TestCase):
    url = "/api/bots/bot/persona-memory"

    def setUp(self) -> None:
        self.reg = RegistryRepo(Path(self.enterContext(tempfile.TemporaryDirectory())))
        for name in ("bot", "other"):
            self.reg.register(name, name, platform="generic_webhook")
        app = create_app(self.reg, ORIGIN, auto_connect=False, admin_token="test-admin")
        self.http = self.enterContext(TestClient(app, base_url=ORIGIN))
        self.http.headers.update({**MUT_HEADERS, "X-Admin-Token": "test-admin"})
        self.manager = app.state.manager
        self.panel = self.manager.get_panel_cached("bot")
        self.mirror = self.panel.folder / "persona_memory.md"
        self.empty = self.http.get(self.url).json()
        self.body = {
            "original": self.empty, "summary": "先听完，再说。\n有时会开玩笑。", "style": "先短后长",
            "traits": ["有耐心"], "interests": ["徒步"], "catchphrases": ["走啊，明天？"],
        }

    def test_rename_preserves_connection_identity_and_settings(self) -> None:
        url = "/api/bots/bot/name"
        old = self.reg.get("bot")
        before = self.panel.state()
        for name in ("  ", "x" * 41, "a\nb", 123):
            self.assertEqual(self.http.put(url, json={"name": name, "original": "bot"}).status_code, 400)
        with patch.object(self.manager, "_start_bot_unlocked") as restart:
            changed = self.http.put(url, json={"name": " 新名字 ", "original": "bot"})
            self.assertEqual(changed.json(), {"name": "新名字"})
            restart.assert_not_called()
        self.assertEqual(self.http.put(url, json={"name": "stale", "original": "bot"}).status_code, 409)
        self.assertEqual(self.reg.get("bot"), {**old, "name": "新名字"})
        self.assertEqual(before, self.panel.state())

    def test_create_without_model_or_corpus_is_isolated_from_settings_and_other_roles(self) -> None:
        before = self.panel.state()
        res = self.http.put(self.url, json=self.body)
        self.assertEqual(res.status_code, 200, res.text)
        saved = res.json()["persona_memory"]
        self.assertEqual(saved, self.http.get(self.url).json())
        self.assertEqual(saved, self.http.get("/api/bots/bot/state").json()["persona_memory"])
        self.assertEqual(self.empty, self.http.get("/api/bots/other/persona-memory").json())
        self.assertEqual(before, self.panel.state())
        self.assertGreater(saved["updated_at"], 0)
        self.assertEqual((saved["sample_count"], saved["corpus_total"], saved["model"]), (0, 0, ""))
        self.assertEqual(self.mirror.stat().st_mode & 0o777, 0o600)
        self.assertIn(self.body["summary"], self.mirror.read_text(encoding="utf-8"))
        self.assertIn("表达习惯：走啊，明天？", self.panel.snapshot("group")["persona_memory"])

    def test_same_second_edits_refresh_runtime_and_cannot_override_a_newer_profile(self) -> None:
        with patch("relic.storage.persona_repo.time.time", return_value=1234567890):
            original = self.panel.save_persona_memory(
                summary="原画像", sample_count=40, corpus_total=100, model="test-model",
            )
            self.assertEqual(self.panel.snapshot("group")["persona_memory"], "原画像")
            body = {**self.body, "original": original}
            saved = self.http.put(self.url, json=body).json()["persona_memory"]
            for key in ("sample_count", "corpus_total", "model", "updated_at"):
                self.assertEqual(saved[key], original[key])
            self.assertIn(body["summary"], self.panel.snapshot("group")["persona_memory"])
            stale = self.http.put(self.url, json={**body, "summary": "过期版本"})
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()["error"], "人物记忆已更新，请刷新后重试")
            changed = self.reg.panel("bot").save_persona_memory(
                summary=saved["summary"], style=saved["style"], traits=saved["traits"],
                interests=saved["interests"], catchphrases=saved["catchphrases"], model="other-model",
            )
            res = self.http.put(self.url, json={**body, "original": saved, "summary": "旧来源"})
            self.assertEqual(res.status_code, 409)
            self.assertEqual(changed, self.panel.get_persona_memory())
            self.assertIn("other-model", self.mirror.read_text(encoding="utf-8"))

    def test_two_independent_writers_have_one_winner(self) -> None:
        ready = Barrier(2)

        def write(panel: CharacterPanel, summary: str) -> str:
            ready.wait()
            try:
                return panel.save_persona_memory(original=self.empty, summary=summary)["summary"]
            except PersonaConflict:
                return ""

        panels = self.panel, self.reg.panel("bot")
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [name for name in pool.map(write, panels, ("甲", "乙")) if name]
        self.assertEqual(winners, [self.panel.get_persona_memory()["summary"]])
        self.assertIn(winners[0], self.mirror.read_text(encoding="utf-8"))

    def test_bad_edits_are_rejected_instead_of_truncated_or_coerced(self) -> None:
        errors = [
            {"summary": " "}, {"summary": "文" * 1601}, {"style": "文" * 601}, {"style": 1},
            {"summary": "\x00"}, {"style": "\ud800"}, {"traits": [1]}, {"traits": [" "]},
            {"traits": ["x"] * 13}, {"traits": ["x" * 41]}, {"interests": "a"},
            {"interests": ["x"] * 17}, {"interests": ["x" * 41]},
            {"catchphrases": ["x"] * 21}, {"catchphrases": ["x" * 61]},
            {"model": "forged"}, {"original": None}, {"original": {}},
            {"original": {**self.empty, "updated_at": False}},
        ]
        for fields in errors:
            with self.subTest(field=next(iter(fields))):
                res = self.http.put(self.url, content=json.dumps({**self.body, **fields}))
                self.assertEqual(res.status_code, 400, res.text)
        self.assertEqual(self.http.put(self.url, json={"summary": "概述"}).status_code, 400)
        self.assertEqual(self.panel.get_persona_memory(), self.empty)
        self.assertFalse(self.mirror.exists())
        valid = {
            "original": self.empty, "summary": "文" * 1600, "style": "文" * 600,
            "traits": ["甲" * 40] * 12, "interests": ["🎵" * 40] * 16, "catchphrases": ["语" * 60] * 20,
        }
        saved = self.http.put(self.url, json=valid).json()["persona_memory"]
        for key in valid.keys() - {"original"}:
            self.assertEqual(saved[key], valid[key])

    def test_request_guards_and_deletion(self) -> None:
        for headers, status in (
            ({"X-Admin-Token": ""}, 401), ({"X-Relic": ""}, 403), ({"Origin": "https://invalid.test"}, 403),
        ):
            self.assertEqual(self.http.put(self.url, headers=headers, json=self.body).status_code, status)
        self.assertEqual(self.http.put(self.url, content=b"x" * 524289).status_code, 413)
        with patch.dict(self.manager.persona_tasks, bot={Future()}):
            self.assertEqual(self.http.put(self.url, json=self.body).status_code, 409)
        with patch.object(self.manager, "epoch_for", side_effect=[1, 2]):
            self.assertEqual(self.http.put(self.url, json=self.body).status_code, 409)
        self.assertEqual(self.http.delete("/api/bots/bot").status_code, 200)
        self.assertEqual(self.http.put(self.url, json=self.body).status_code, 404)
        self.assertEqual(self.panel.get_persona_memory(), self.empty)
        self.assertFalse(self.mirror.exists())
