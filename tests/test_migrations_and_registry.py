"""Tests for explicit schema/config migrations, multi-bot account isolation, and origin credential guards."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from relic.platforms.onebot import provisioning as setup_napcat
from relic.providers.media import save_sticker_bytes
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.migrations import Migration, run_migrations
from relic.storage.panel import CharacterPanel
from relic.storage.registry_repo import RegistryRepo
from tests.helpers import make_png_bytes


class TestMigrationsAndRegistry(unittest.TestCase):
    def test_explicit_schema_migrations_upgrade_legacy_unversioned_dbs_and_reject_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Craft a pre-v3 legacy state.db with single-column PK `messages(mid)` and `media(mid)`
            legacy_state_path = root / "legacy_state.db"
            raw_conn = sqlite3.connect(legacy_state_path)
            raw_conn.execute(
                "CREATE TABLE messages(chat TEXT, mid INTEGER PRIMARY KEY, speaker TEXT, text TEXT, ts INTEGER, proactive INTEGER, reaction_to TEXT, answered INTEGER)"
            )
            raw_conn.execute("INSERT INTO messages VALUES('88888', 101, '老群友', '旧库消息', 1700000000, 0, NULL, 0)")
            raw_conn.execute("CREATE TABLE media(mid INTEGER PRIMARY KEY, refs TEXT)")
            raw_conn.execute("INSERT INTO media VALUES(101, '[[\"image\", \"https://qpic.cn/1.png\"]]')")
            raw_conn.commit()
            raw_conn.close()

            upgraded_state = ChatStateRepo(legacy_state_path)
            self.assertEqual(upgraded_state.schema_version(), 4)
            parent = upgraded_state.parent("88888", "101")
            self.assertIsNotNone(parent)
            assert parent is not None
            self.assertEqual(parent[2], "旧库消息")
            self.assertIsNotNone(upgraded_state.media_for("88888", "101", None, "看图"))
            upgraded_state.close()

            # 2. Future schema version must refuse downgrade
            fut_db = sqlite3.connect(legacy_state_path)
            fut_db.execute("INSERT INTO schema_migrations VALUES(99, 'future_v99', 1700000000.0)")
            fut_db.commit()
            with self.assertRaises(RuntimeError):
                run_migrations(fut_db, [Migration(1, "v1", lambda _db: None)])
            fut_db.close()

    def test_multi_bot_isolation_account_mix_and_platform_lock_across_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            self.assertEqual(reg.schema_version(), 3)
            reg.register("char_a", "角色A", "ws://127.0.0.1:18786", self_id="100001", owner="200001")
            reg.register("char_b", "角色B", "ws://127.0.0.1:19786", self_id="100002")

            pa, pb = reg.panel("char_a"), reg.panel("char_b")
            pa.apply_import_atomic("a.txt", "txt", [("你好", "我是A的原话", "A", 1000)])
            pb.apply_import_atomic("b.txt", "txt", [("你好", "我是B的原话", "B", 1000)])

            self.assertEqual(pa.list_batches()["total_pairs"], 1)
            self.assertEqual(pb.list_batches()["total_pairs"], 1)
            self.assertNotEqual(pa.search_corpus("你好")[0]["reply"], pb.search_corpus("你好")[0]["reply"])

            # Account-mix guard prevents overwriting an existing bot_id with a different QQ
            with self.assertRaises(ValueError):
                reg.register("char_a", "角色A", "ws://127.0.0.1:18786", self_id="999999")

            # update_identity cannot overwrite bound account either
            with self.assertRaises(ValueError):
                reg.update_identity("char_a", "999999")

            # Explicit owner clear works
            reg.register("char_a", "角色A", "ws://127.0.0.1:18786", clear_owner=True)
            entry = reg.get("char_a")
            assert entry is not None
            self.assertIsNone(entry["owner"])

            # Deleting char_a preserves bot_accounts binding -> cannot re-register char_a as webhook or different QQ!
            reg.delete_bot("char_a")
            with self.assertRaises(ValueError):
                reg.register(
                    "char_a",
                    "换平台攻击",
                    platform="generic_webhook",
                    platform_config={"inbound_secret": "s123"},
                )
            with self.assertRaises(ValueError):
                reg.register("char_a", "换号攻击", "ws://127.0.0.1:18786", self_id="888888")

    def test_concurrent_atomic_bind_identity_race(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("race_bot", "竞态角色", "ws://127.0.0.1:19991")
            barrier = threading.Barrier(2)
            outcomes: list[tuple[bool, str]] = []
            lock = threading.Lock()

            def _worker(uid: str) -> None:
                barrier.wait()
                res = reg.bind_identity("race_bot", uid)
                with lock:
                    outcomes.append(res)

            t1 = threading.Thread(target=_worker, args=("111111",))
            t2 = threading.Thread(target=_worker, args=("222222",))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            wins = [ok for ok, _ in outcomes if ok]
            losses = [ok for ok, _ in outcomes if not ok]
            self.assertEqual(len(wins), 1)
            self.assertEqual(len(losses), 1)
            bound_uids = {uid for _, uid in outcomes}
            self.assertEqual(len(bound_uids), 1)

    def test_origin_change_secret_guards_and_env_namespace_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "char_a",
                "角色A",
                "ws://127.0.0.1:18786",
                http_url="http://127.0.0.1:18787",
                access_token="secret-token-123",
                webui_url="http://127.0.0.1:6199",
                webui_token="webui-tok-123",
            )
            with self.assertRaises(ValueError):
                reg.register("char_a", "角色A", "ws://127.0.0.1:19999")
            with self.assertRaises(ValueError):
                reg.update_webui("char_a", "http://127.0.0.1:6200")

            reg.save_api_config("https://api.example.com/v1", "sk-1234567890", "chat-1", "")
            with self.assertRaises(ValueError):
                reg.save_api_config("https://evil.example.net/v1", "", "chat-1", "")

            # Namespace isolation between RELIC_* and TUNER_*
            reg_env = RegistryRepo(Path(td) / "env_sub")
            env = {
                "TUNER_BASE_URL": "https://old.example/v1",
                "TUNER_API_KEY": "sk-legacy-secret",
                "RELIC_BASE_URL": "https://new.example/v1",
            }
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("RELIC_API_KEY", None)
                cfg = reg_env.get_api_config()
                self.assertEqual(cfg["base_url"], "https://new.example/v1")
                self.assertEqual(cfg["api_key"], "")

    def test_legacy_panel_settings_migration_v2_and_napcat_provisioning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            bot_dir = data_dir / "legacy_bot"
            bot_dir.mkdir()
            p = CharacterPanel(bot_dir)
            asset_id, fname = save_sticker_bytes(bot_dir, make_png_bytes())
            p.add_asset(asset_id, fname, "u1", 1000, fname)
            p.apply_import_atomic("old.jsonl", "onebot", [("", "历史原话测试", "u1", 1000)])
            legacy_body = {
                "profiles": {"0": [0, 1, 1, True]},
                "bank": [
                    [{"id": "q01", "text": "旧语录", "on": True}],
                    [{"id": asset_id, "text": "哈哈", "on": True}],
                ],
                "persona": "旧设定",
                "quiet_hours": [8, 22],
                "disabled_groups": ["123456"],
                "auto_collect": {"enabled": True, "targets": ["555555"]},
                "live_reply": True,
            }
            with p.db() as db:
                db.execute("DELETE FROM schema_migrations WHERE version=2")
                db.execute("UPDATE settings SET rev=5, body=? WHERE id=1", (json.dumps(legacy_body),))

            p2 = CharacterPanel(bot_dir)
            self.assertEqual(p2.schema_version(), 2)
            rev, st = p2.state()
            self.assertEqual(rev, 5)
            self.assertEqual(st["schema_version"], 2)
            self.assertFalse(st["dry_run_in_observe"])
            self.assertEqual(st["enabled_groups"], [])
            self.assertFalse(st["stickers_enabled"])
            self.assertEqual(len(st["stickers"]), 1)
            self.assertEqual(st["proactive_interval"], 600)
            self.assertEqual(st["auto_collect"], {"enabled": True, "targets": ["555555"]})
            self.assertTrue(st["live_reply"])
            self.assertEqual(p2.list_batches()["total_pairs"], 1)
            snap = p2.snapshot("123456")
            self.assertFalse(snap["enabled"])
            self.assertEqual(snap["labels"], {})

            # Provisioning per-bot isolation & safe offline corpus mount
            i1 = setup_napcat.ensure_napcat_instance(
                bot_id="qq_main", webui_port=6199, ws_port=18786, http_port=18787, data_dir=data_dir
            )
            i2 = setup_napcat.ensure_napcat_instance(
                bot_id="role2", webui_port=6200, ws_port=18788, http_port=18789, data_dir=data_dir
            )
            self.assertNotEqual(i1["instance_dir"], i2["instance_dir"])
            self.assertNotEqual(i1["access_token"], i2["access_token"])
            self.assertNotEqual(i1["webui_token"], i2["webui_token"])

            dst_panel = CharacterPanel(data_dir / "role2")
            drev, dst = dst_panel.state()
            dst["enabled_groups"] = ["123456"]
            dst["persona"] = "自定义角色"
            dst["live_reply"] = True
            dst_panel.save(drev, dst)

            setup_napcat.provision_bot(
                i2,
                bot_id="role2",
                bot_name="角色2",
                data_dir=data_dir,
                mount_offline_corpus=str(p2.path),
            )
            _, after = CharacterPanel(data_dir / "role2").state()
            self.assertEqual(after["enabled_groups"], ["123456"])
            self.assertEqual(after["persona"], "自定义角色")
            self.assertTrue(after["live_reply"])
            self.assertEqual(CharacterPanel(data_dir / "role2").list_batches()["total_pairs"], 1)

    def test_legacy_partial_columns_null_keys_ambiguous_media_and_strict_settings_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Partial-column legacy state.db with NULL keys, duplicate mid across chats, and orphan/ambiguous media
            db_path = root / "partial_legacy.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE messages(chat TEXT, mid TEXT, speaker TEXT, text TEXT, ts INTEGER)")
            conn.execute("INSERT INTO messages VALUES('g1', 'm_uniq', 'A', '唯一消息', 1700000001)")
            conn.execute("INSERT INTO messages VALUES('g1', 'm_dup', 'A', '群1同号消息', 1700000002)")
            conn.execute("INSERT INTO messages VALUES('g2', 'm_dup', 'B', '群2同号消息', 1700000003)")
            conn.execute("INSERT INTO messages VALUES(NULL, NULL, 'C', '空主键旧记录', 0)")
            conn.execute("CREATE TABLE media(mid TEXT, refs TEXT)")
            conn.execute("INSERT INTO media VALUES('m_uniq', '[[\"image\", \"https://qpic.cn/u.png\"]]')")
            conn.execute("INSERT INTO media VALUES('m_dup', '[[\"image\", \"https://qpic.cn/ambig.png\"]]')")
            conn.execute("INSERT INTO media VALUES('m_orphan', '[[\"image\", \"https://qpic.cn/orp.png\"]]')")
            conn.commit()
            conn.close()

            st_repo = ChatStateRepo(db_path)
            self.assertEqual(st_repo.schema_version(), 4)
            # Unique media migrated accurately; ambiguous media NOT leaked to g1 or g2, preserved in quarantine!
            self.assertIsNotNone(st_repo.media_for("g1", "m_uniq", None, "看图"))
            self.assertIsNone(st_repo.media_for("g1", "m_dup", None, "看图"))
            self.assertIsNone(st_repo.media_for("g2", "m_dup", None, "看图"))
            with st_repo.lock:
                cols = {c[1] for c in st_repo.db.execute("PRAGMA table_info(messages)").fetchall()}
                self.assertIn("uid", cols)
                self.assertIn("is_backfilled", cols)
                total_msgs = st_repo.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                self.assertEqual(total_msgs, 4)
                quarantined = dict(
                    st_repo.db.execute("SELECT mid, reason FROM media_legacy_unmatched").fetchall()
                )
                self.assertEqual(quarantined["m_dup"], "ambiguous_multiple_chats")
                self.assertEqual(quarantined["m_orphan"], "orphan_no_matching_message")
            st_repo.close()

            # Future state.db version closes connection cleanly on constructor error
            fut_state_path = root / "future_state.db"
            c2 = sqlite3.connect(fut_state_path)
            c2.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)")
            c2.execute("INSERT INTO schema_migrations VALUES(99, 'v99', 1.0)")
            c2.commit()
            c2.close()
            with self.assertRaises(RuntimeError):
                ChatStateRepo(fut_state_path)

            # 2. Strict settings migration: corrupt JSON preserved, future version rejected, "false" -> False
            corrupt_dir = root / "corrupt_bot"
            p_ok = CharacterPanel(corrupt_dir)
            with p_ok.db() as db:
                db.execute("DELETE FROM schema_migrations WHERE version=2")
                db.execute("UPDATE settings SET body='{corrupt_json' WHERE id=1")
            with self.assertRaises(RuntimeError):
                CharacterPanel(corrupt_dir)
            check_conn = sqlite3.connect(corrupt_dir / "panel.db")
            raw_preserved = check_conn.execute("SELECT body FROM settings WHERE id=1").fetchone()[0]
            check_conn.close()
            self.assertEqual(raw_preserved, "{corrupt_json")

            fut_bot_dir = root / "future_bot"
            p_fut = CharacterPanel(fut_bot_dir)
            with p_fut.db() as db:
                db.execute(
                    "UPDATE settings SET body=? WHERE id=1",
                    (json.dumps({"schema_version": 99, "live_reply": False}),),
                )
            with self.assertRaises(RuntimeError):
                p_fut.state()

            str_bool_dir = root / "str_bool_bot"
            p_sb = CharacterPanel(str_bool_dir)
            with p_sb.db() as db:
                db.execute("DELETE FROM schema_migrations WHERE version=2")
                db.execute(
                    "UPDATE settings SET body=? WHERE id=1",
                    (json.dumps({"live_reply": "false", "stickers_enabled": "0"}),),
                )
            p_sb2 = CharacterPanel(str_bool_dir)
            _, sb_state = p_sb2.state()
            self.assertFalse(sb_state["live_reply"])
            self.assertFalse(sb_state["stickers_enabled"])

    def test_unbound_bot_delete_platform_lock_and_webhook_secret_clear_origin_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            # 1. Unbound bot (no self_id yet) deleted -> still permanently locked to onebot_v11!
            reg.register("unbound_role", "未绑号角色", "ws://127.0.0.1:18786")
            p = reg.panel("unbound_role")
            rev, st = p.state()
            st["live_reply"] = True
            st["enabled_groups"] = ["123456"]
            p.save(rev, st)
            self.assertTrue(reg.delete_bot("unbound_role"))

            with self.assertRaises(ValueError):
                reg.register(
                    "unbound_role",
                    "企图切换Webhook",
                    platform="generic_webhook",
                    platform_config={"inbound_secret": "sec-1"},
                )

            # 2. Webhook callback_url clear purges outbound_token; origin change blocks reuse; explicit clear covers all fields
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={
                    "inbound_secret": "in-sec-1",
                    "callback_url": "https://cb1.example.com/hook",
                    "outbound_token": "out-secret-1",
                },
            )
            e1 = reg.get("wh_role")
            assert e1 is not None
            self.assertEqual(e1["access_token"], "out-secret-1")
            self.assertTrue(reg.public_platform_config(e1["platform_config_dict"])["has_outbound_token"])

            # Direct domain change without new token must fail
            with self.assertRaises(ValueError):
                reg.register(
                    "wh_role",
                    "Webhook角色",
                    platform="generic_webhook",
                    platform_config={"callback_url": "https://evil.example.org/hook"},
                )

            # Clearing callback_url="" purges outbound_token from BOTH platform_config and bots.access_token!
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"callback_url": ""},
            )
            e2 = reg.get("wh_role")
            assert e2 is not None
            self.assertEqual(e2["access_token"], "")
            self.assertEqual(e2["platform_config_dict"].get("outbound_token"), "")

            # Setting a new callback_url now has ZERO old token
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"callback_url": "https://cb2.example.org/hook"},
            )
            e3 = reg.get("wh_role")
            assert e3 is not None
            self.assertEqual(e3["access_token"], "")
            self.assertEqual(e3["platform_config_dict"].get("outbound_token"), "")

            # Setting token then explicitly clearing via clear_outbound_token clears all fields
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"callback_url": "https://cb2.example.org/hook", "outbound_token": "tok-2"},
            )
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"callback_url": "https://cb2.example.org/hook", "clear_outbound_token": True},
            )
            e4 = reg.get("wh_role")
            assert e4 is not None
            self.assertEqual(e4["access_token"], "")
            self.assertEqual(e4["platform_config_dict"].get("outbound_token"), "")
