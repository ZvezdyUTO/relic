"""Tests for CLI subcommands, read-only NapCat provisioning queries, offline migration, and server lock."""

from __future__ import annotations

import fcntl
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from relic.cli.main import cli_migrate, main as cli_main
from relic.platforms.onebot import provisioning
from relic.storage.panel import CharacterPanel


class TestCliAndProvisioning(unittest.TestCase):
    def test_print_dir_is_pure_readonly_and_normalizes_bot_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "fresh_data"
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli_main(
                    [
                        "provision-napcat",
                        "--print-dir",
                        "--bot-id",
                        "Role_Alpha",
                        "--data-dir",
                        str(data_dir),
                    ]
                )
            printed = buf.getvalue().strip()
            self.assertEqual(printed, str(data_dir / "napcat-instances" / "role_alpha"))
            # Strictly zero directories or files written by --print-dir!
            self.assertFalse(data_dir.exists())

    def test_env_port_resolution_and_offline_corpus_mount_with_persona_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            offline_src = root / "offline_src"
            src_panel = CharacterPanel(offline_src)
            src_panel.apply_import_atomic(
                "seed.txt",
                "txt",
                [("你好", "离线语料原话", "u1", 1000)],
            )
            src_panel.save_persona_memory(
                summary="离线提炼的人物记忆",
                traits=["冷静"],
                style="简短",
                sample_count=1,
                corpus_total=1,
                model="test-m",
            )

            data_dir = root / "data"
            with patch.dict(os.environ, {"RELIC_NAPCAT_WEBUI_PORT": "6288", "RELIC_NAPCAT_WS_PORT": "18886"}):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli_main(
                        [
                            "provision-napcat",
                            "--provision",
                            "--bot-id",
                            "Role_Upper",
                            "--bot-name",
                            "大写角色",
                            "--data-dir",
                            str(data_dir),
                            "--mount-corpus",
                            str(src_panel.path),
                        ]
                    )
                summary = json.loads(buf.getvalue())
                self.assertEqual(summary["bot_id"], "role_upper")
                self.assertEqual(summary["webui_url"], "http://127.0.0.1:6288")
                self.assertEqual(summary["ws_url"], "ws://127.0.0.1:18886")
                self.assertTrue(summary["corpus_mounted"])
                self.assertEqual(summary["corpus_mount_status"], "mounted")
                # Persona memory markdown mirror was also generated in destination bot dir!
                self.assertTrue((data_dir / "role_upper" / "persona_memory.md").is_file())

                # Second mount onto non-empty corpus reports skipped_non_empty_destination
                info2 = provisioning.ensure_napcat_instance(bot_id="Role_Upper", data_dir=data_dir)
                summary2 = provisioning.provision_bot(
                    info2,
                    bot_id="Role_Upper",
                    data_dir=data_dir,
                    mount_offline_corpus=str(src_panel.path),
                )
                self.assertFalse(summary2["corpus_mounted"])
                self.assertEqual(summary2["corpus_mount_status"], "skipped_non_empty_destination")

    def test_cli_migrate_offline_dir_and_server_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            offline_dir = root / "standalone_corpus"
            p = CharacterPanel(offline_dir)
            with p.db() as db:
                db.execute("DELETE FROM schema_migrations WHERE version=2")

            data_dir = root / "data"
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli_migrate(data_dir, offline_dirs=[str(offline_dir)])
            self.assertEqual(CharacterPanel(offline_dir).schema_version(), 2)

            # Hold server.lock exclusively -> cli_migrate must detect running server and exit cleanly
            data_dir.mkdir(parents=True, exist_ok=True)
            lock_fh = (data_dir / "server.lock").open("w")
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaises(SystemExit):
                    cli_migrate(data_dir)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
