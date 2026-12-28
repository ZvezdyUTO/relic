"""Tests for explicit account unbinding (preserving character), local NapCat cleanup, and reconnection."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from relic.platforms.onebot.login import login_policy
from relic.platforms.onebot.provisioning import ensure_napcat_instance, instance_paths, stop_napcat_instance
from relic.runtime.manager import BotManager
from relic.storage.registry_repo import RegistryRepo
from relic.web.app_factory import create_app

ORIGIN = "http://127.0.0.1:18785"
MUT_HEADERS = {"Origin": ORIGIN, "X-Relic": "1"}


class TestUnbindRegistryAndNapCat(unittest.TestCase):
    def test_registry_unbind_clears_account_keeps_platform_lock_and_allows_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register("char_a", "角色A", "ws://127.0.0.1:18786", self_id="100001")
            reg.register("char_b", "角色B", "ws://127.0.0.1:18788")

            # Optimistic mismatch fails without mutating state
            with self.assertRaises(RuntimeError):
                reg.unbind_account("char_a", expected_self_id="999999")
            self.assertEqual(reg.get_bound_account("char_a"), "100001")

            res = reg.unbind_account("char_a", expected_self_id="100001")
            self.assertEqual(res["previous_self_id"], "100001")
            self.assertEqual(res["platform"], "onebot_v11")
            entry = reg.get("char_a")
            assert entry is not None
            self.assertEqual(entry["self_id"], "")
            self.assertEqual(entry["active"], 0)
            self.assertEqual(entry["status"], "已解绑账号")
            self.assertEqual(reg.get_bound_account("char_a"), "")
            self.assertEqual(reg.get_bound_platform("char_a"), "onebot_v11")

            # Second unbind fails cleanly
            with self.assertRaises(ValueError):
                reg.unbind_account("char_a")

            # Platform lock is still preserved (cannot switch char_a to generic_webhook)
            with self.assertRaises(ValueError):
                reg.register(
                    "char_a",
                    "换平台失败",
                    platform="generic_webhook",
                    platform_config={"inbound_secret": "sec123"},
                )

            # Old QQ can bind to char_b, and new QQ can bind to char_a
            ok_b, bound_b = reg.bind_identity("char_b", "100001")
            self.assertTrue(ok_b)
            self.assertEqual(bound_b, "100001")

            ok_a, bound_a = reg.bind_identity("char_a", "200002")
            self.assertTrue(ok_a)
            self.assertEqual(bound_a, "200002")
            self.assertEqual(reg.get_bound_account("char_a"), "200002")

    def test_stop_napcat_instance_local_clears_auto_login_and_stops_processes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            info = ensure_napcat_instance(
                bot_id="alice",
                webui_port=6210,
                ws_port=18810,
                http_port=18811,
                data_dir=data_dir,
            )
            _, _, _, config_dir = instance_paths("alice", data_dir=data_dir)
            webui_path = config_dir / "webui.json"
            cfg = json.loads(webui_path.read_text(encoding="utf-8"))
            cfg["autoLoginAccount"] = "100001"
            webui_path.write_text(json.dumps(cfg), encoding="utf-8")

            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=True),
                patch(
                    "relic.platforms.onebot.provisioning._stop_napcat_units",
                    return_value=["relic-napcat-alice-deadbeef.service"],
                ) as stop_units,
                patch(
                    "relic.platforms.onebot.provisioning._terminate_instance_pids",
                    return_value=[4242],
                ) as kill_pids,
            ):
                res = stop_napcat_instance(
                    "alice",
                    webui_url=info["webui_url"],
                    ws_url=info["ws_url"],
                    http_url=info["http_url"],
                    data_dir=data_dir,
                )

            self.assertTrue(res["local"])
            self.assertTrue(res["auto_login_cleared"])
            self.assertTrue(res["stopped"])
            self.assertEqual(res["killed_pids"], [4242])
            self.assertEqual(res["systemd_unit"], "relic-napcat-alice-deadbeef.service")
            self.assertEqual(res["warning"], "")
            stop_units.assert_called_once()
            kill_pids.assert_called_once()

            after = json.loads(webui_path.read_text(encoding="utf-8"))
            self.assertEqual(after["autoLoginAccount"], "")
            self.assertEqual(after["token"], info["webui_token"])

    def test_stop_napcat_instance_skips_remote_and_handles_corrupt_webui_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            _, _, _, config_dir = instance_paths("alice", data_dir=data_dir)
            config_dir.mkdir(parents=True, exist_ok=True)
            webui_path = config_dir / "webui.json"
            webui_path.write_text(json.dumps({"autoLoginAccount": "100001"}), encoding="utf-8")

            # Remote gateway must not touch local webui.json or local processes
            with (
                patch("relic.platforms.onebot.provisioning._user_systemd") as sysd,
                patch("relic.platforms.onebot.provisioning._terminate_instance_pids") as kill_pids,
            ):
                remote_res = stop_napcat_instance(
                    "alice",
                    webui_url="http://192.168.1.99:6199",
                    ws_url="ws://192.168.1.99:18786",
                    data_dir=data_dir,
                )
            self.assertFalse(remote_res["local"])
            self.assertFalse(remote_res["auto_login_cleared"])
            self.assertFalse(remote_res["stopped"])
            sysd.assert_not_called()
            kill_pids.assert_not_called()
            self.assertEqual(
                json.loads(webui_path.read_text(encoding="utf-8"))["autoLoginAccount"], "100001"
            )

            # Corrupt local webui.json records warning but still terminates matching local PIDs
            webui_path.write_text("{corrupt", encoding="utf-8")
            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                patch(
                    "relic.platforms.onebot.provisioning._terminate_instance_pids",
                    return_value=[7777],
                ) as kill_pids,
            ):
                corrupt_res = stop_napcat_instance(
                    "alice",
                    ws_url="ws://127.0.0.1:18786",
                    data_dir=data_dir,
                )
            self.assertTrue(corrupt_res["local"])
            self.assertTrue(corrupt_res["stopped"])
            self.assertEqual(corrupt_res["killed_pids"], [7777])
            self.assertTrue(corrupt_res["warning"])
            kill_pids.assert_called_once()

    def test_stop_napcat_non_transient_aborts_kill_and_post_shutdown_reclear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            _, _, _, config_dir = instance_paths("alice", data_dir=data_dir)
            config_dir.mkdir(parents=True, exist_ok=True)
            webui_path = config_dir / "webui.json"
            # UTF-8 BOM JSON is supported
            webui_path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"autoLoginAccount": "100001"}).encode("utf-8"))

            # Non-transient systemd service refusal MUST abort PID termination
            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=True),
                patch(
                    "relic.platforms.onebot.provisioning._stop_napcat_units",
                    side_effect=ValueError("同名服务 relic-napcat-alice.service 不属于控制台，未执行停止"),
                ),
                patch("relic.platforms.onebot.provisioning._terminate_instance_pids") as kill_pids,
            ):
                refused = stop_napcat_instance(
                    "alice",
                    ws_url="ws://127.0.0.1:18786",
                    data_dir=data_dir,
                )
            self.assertFalse(refused["stopped"])
            self.assertEqual(refused["killed_pids"], [])
            self.assertIn("不属于控制台", refused["warning"])
            kill_pids.assert_not_called()

            # If NapCat rewrites autoLoginAccount during shutdown, post-stop re-check clears it again
            def _rewrite_on_kill(_bot_id: str, *, data_dir: Path) -> list[int]:
                webui_path.write_text(json.dumps({"autoLoginAccount": "100001"}), encoding="utf-8")
                return [5555]

            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                patch(
                    "relic.platforms.onebot.provisioning._terminate_instance_pids",
                    side_effect=_rewrite_on_kill,
                ),
            ):
                res = stop_napcat_instance(
                    "alice",
                    ws_url="ws://127.0.0.1:18786",
                    data_dir=data_dir,
                )
            self.assertTrue(res["stopped"])
            self.assertTrue(res["auto_login_cleared"])
            self.assertEqual(json.loads(webui_path.read_text(encoding="utf-8"))["autoLoginAccount"], "")

            # Symlink webui.json is refused safely
            target = Path(td) / "outside.json"
            target.write_text(json.dumps({"autoLoginAccount": "100001"}), encoding="utf-8")
            webui_path.unlink()
            webui_path.symlink_to(target)
            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                patch("relic.platforms.onebot.provisioning._terminate_instance_pids", return_value=[]),
            ):
                sym_res = stop_napcat_instance(
                    "alice",
                    ws_url="ws://127.0.0.1:18786",
                    data_dir=data_dir,
                )
            self.assertFalse(sym_res["auto_login_cleared"])
            self.assertIn("不是常规文件", sym_res["warning"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["autoLoginAccount"], "100001")


class TestUnbindRuntimeAndWebAPI(unittest.IsolatedAsyncioTestCase):
    async def test_unbind_bumps_rev_when_already_locked_preserves_data_epoch_and_blocks_racy_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "alice",
                "爱丽丝",
                "ws://127.0.0.1:18826",
                http_url="http://127.0.0.1:18827",
                self_id="100001",
            )
            panel = reg.panel("alice")
            rev0, st0 = panel.state()
            self.assertFalse(st0["live_reply"])

            entered_fetch = asyncio.Event()
            release_fetch = asyncio.Event()

            fake_napcat = MagicMock()

            async def _slow_fetch(**_kwargs):
                entered_fetch.set()
                await release_fetch.wait()
                return [("777777", "旧号群")]

            fake_napcat.fetch_group_list = AsyncMock(side_effect=_slow_fetch)
            mgr = BotManager(reg, napcat=fake_napcat, auto_connect=False)
            data_epoch_before = mgr.epoch_for("alice")
            conn_epoch_before = mgr.conn_epoch_for("alice")

            sync_task = asyncio.create_task(mgr.sync_groups("alice"))
            await entered_fetch.wait()

            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                patch("relic.platforms.onebot.provisioning._terminate_instance_pids", return_value=[]),
            ):
                res = await mgr.unbind_account("alice", expected_self_id="100001")

            # P0 #1: rev bumped even when live_reply was already False -> stale save fails!
            self.assertGreater(res["rev"], rev0)
            self.assertFalse(res["safety_engaged"])
            st0["live_reply"] = True
            with self.assertRaises(RuntimeError):
                panel.save(rev0, st0)

            # P1 #8: data epoch unchanged (manual enrichment/persona jobs stay valid), conn_epoch bumped
            self.assertEqual(mgr.epoch_for("alice"), data_epoch_before)
            self.assertGreater(mgr.conn_epoch_for("alice"), conn_epoch_before)

            # P1 #6: racy sync_groups rejects stale rooms writeback
            release_fetch.set()
            with self.assertRaises(ConnectionError):
                await sync_task
            self.assertNotIn("777777", panel.list_rooms())
            await mgr.stop_all()

    async def test_connect_is_idempotent_and_webhook_unbind_rebind_works(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            reg.register(
                "wh_role",
                "Webhook角色",
                platform="generic_webhook",
                platform_config={"inbound_secret": "sec123"},
                self_id="wh_user_1",
            )
            mgr = BotManager(reg, auto_connect=True)
            await mgr.start_background()
            try:
                rt1 = mgr.runtimes["wh_role"]
                # P1 #5: connect_bot on already-active running bot is idempotent (same runtime object)
                res_idem = await mgr.connect_bot("wh_role")
                self.assertTrue(res_idem["active"])
                self.assertIs(mgr.runtimes["wh_role"], rt1)

                # Unbind stops runtime and marks account_unbound
                ub = await mgr.unbind_account("wh_role", expected_self_id="wh_user_1")
                self.assertTrue(ub["account_unbound"])
                self.assertNotIn("wh_role", mgr.runtimes)

                # While unbound, webhook ingest fails
                with self.assertRaises(RuntimeError):
                    await mgr.ingest_webhook_event(
                        "wh_role",
                        {
                            "self_id": "wh_user_1",
                            "chat_id": "room_1",
                            "sender_id": "u1",
                            "message_id": "m1",
                            "text": "hello",
                        },
                    )

                # Reconnect starts fresh runtime and allows new account wh_user_2 to bind
                c_res = await mgr.connect_bot("wh_role")
                self.assertTrue(c_res["active"])
                self.assertFalse(c_res["account_unbound"])
                self.assertIn("wh_role", mgr.runtimes)
                ing = await mgr.ingest_webhook_event(
                    "wh_role",
                    {
                        "self_id": "wh_user_2",
                        "chat_id": "room_1",
                        "sender_id": "u1",
                        "message_id": "m2",
                        "text": "hi new account",
                    },
                )
                self.assertTrue(ing["ok"])
                self.assertEqual(reg.get_bound_account("wh_role"), "wh_user_2")
            finally:
                await mgr.stop_all()
    async def test_manager_unbind_engages_safety_lock_skips_auto_start_and_unblocks_login_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            reg = RegistryRepo(data_dir)
            info = ensure_napcat_instance(
                bot_id="alice",
                webui_port=6220,
                ws_port=18820,
                http_port=18821,
                data_dir=data_dir,
            )
            _, _, _, config_dir = instance_paths("alice", data_dir=data_dir)
            webui_path = config_dir / "webui.json"
            wcfg = json.loads(webui_path.read_text(encoding="utf-8"))
            wcfg["autoLoginAccount"] = "100001"
            webui_path.write_text(json.dumps(wcfg), encoding="utf-8")

            reg.register(
                "alice",
                "爱丽丝",
                info["ws_url"],
                http_url=info["http_url"],
                access_token=info["access_token"],
                webui_url=info["webui_url"],
                webui_token=info["webui_token"],
                self_id="100001",
            )
            reg.register("bob", "鲍勃", "ws://127.0.0.1:18822", self_id="100001")

            # Before unbinding alice, bob is blocked by alice's autoLoginAccount on 100001
            bob_entry = reg.get("bob")
            assert bob_entry is not None
            self.assertTrue(login_policy(reg, bob_entry).blocked)

            panel = reg.panel("alice")
            panel.apply_import_atomic("seed.txt", "txt", [("你好", "我在这", "爱丽丝", 1000)])
            rev, st = panel.state()
            st["live_reply"] = True
            st["enabled_groups"] = ["888888"]
            st["persona"] = "保留的人格设定"
            st["private_chat"] = {"enabled": True, "whitelist": ["555555"]}
            panel.save(rev, st)

            mgr = BotManager(reg, auto_connect=False)
            revoke_spy = AsyncMock()
            mgr.acp_pool.revoke_bot_tools = revoke_spy  # type: ignore[method-assign]

            with (
                patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                patch(
                    "relic.platforms.onebot.provisioning._terminate_instance_pids",
                    return_value=[9191],
                ),
            ):
                res = await mgr.unbind_account("alice", expected_self_id="100001")

            self.assertTrue(res["ok"])
            self.assertEqual(res["previous_self_id"], "100001")
            self.assertFalse(res["live_reply"])
            self.assertTrue(res["safety_engaged"])
            self.assertTrue(res["napcat"]["auto_login_cleared"])
            self.assertTrue(res["napcat"]["stopped"])
            revoke_spy.assert_awaited_once()

            # Character data & rules preserved, global safety lock engaged
            rev_after, st_after = reg.panel("alice").state()
            self.assertEqual(rev_after, res["rev"])
            self.assertFalse(st_after["live_reply"])
            self.assertEqual(st_after["enabled_groups"], ["888888"])
            self.assertEqual(st_after["persona"], "保留的人格设定")
            self.assertEqual(st_after["private_chat"], {"enabled": True, "whitelist": ["555555"]})
            self.assertEqual(reg.panel("alice").list_batches()["total_pairs"], 1)

            # Bob is now unblocked for QQ 100001, and alice is unblocked for new QQ 200002
            self.assertEqual(login_policy(reg, bob_entry).blocked, "")
            alice_entry = reg.get("alice")
            assert alice_entry is not None
            self.assertEqual(login_policy(reg, alice_entry, "200002").blocked, "")

            # sync_groups refuses offline fetch for unbound/inactive bot
            with self.assertRaises(ConnectionError):
                await mgr.sync_groups("alice")

            # start_background must NOT auto-connect unbound/inactive bots,
            # while still starting active bots and retrying failed-to-start bots
            reg.register("retry_bot", "失败重试", "ws://127.0.0.1:18824", self_id="300003")
            reg.set_active("retry_bot", False, "启动失败（RuntimeError）")
            mgr2 = BotManager(reg, auto_connect=True)
            started: list[str] = []

            async def _fake_start(bid: str) -> None:
                started.append(bid)

            mgr2.start_bot = _fake_start  # type: ignore[method-assign]
            await mgr2.start_background()
            if mgr2._auto_card_task:
                mgr2._auto_card_task.cancel()
                try:
                    await mgr2._auto_card_task
                except asyncio.CancelledError:
                    pass
            self.assertNotIn("alice", started)
            self.assertIn("bob", started)
            self.assertIn("retry_bot", started)
            await mgr.stop_all()
            await mgr2.stop_all()

    def test_web_api_unbind_and_connect_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg = RegistryRepo(Path(td))
            fake_napcat = MagicMock()
            fake_napcat.probe_status = AsyncMock(
                return_value={
                    "platform": "onebot_v11",
                    "configured": True,
                    "has_webui": True,
                    "state": "waiting_qr",
                    "online": False,
                    "uin": "",
                    "nickname": "",
                    "onebot_ok": False,
                    "webui_ok": True,
                    "qrcode_data_uri": "",
                    "has_qrcode": False,
                    "can_login": True,
                    "login_error": "",
                    "quick_accounts": [],
                    "checked_at": 1.0,
                    "errors": [],
                }
            )
            fake_napcat.quick_login = AsyncMock(return_value={"ok": True, "uin": "200002"})
            fake_napcat.fetch_group_list = AsyncMock(return_value=[("888888", "测试群")])

            app = create_app(reg, ORIGIN, napcat_client=fake_napcat, auto_connect=False)
            with TestClient(app, base_url=ORIGIN) as client:
                create = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "role_switch",
                        "name": "换号角色",
                        "ws_url": "ws://127.0.0.1:18830",
                        "http_url": "http://127.0.0.1:18831",
                        "webui_url": "http://127.0.0.1:6230",
                        "self_id": "100001",
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(create.status_code, 200)

                st0 = client.get("/api/bots/role_switch/state").json()
                st0["state"]["live_reply"] = True
                st0["state"]["enabled_groups"] = ["888888"]
                save = client.post(
                    "/api/bots/role_switch/save",
                    json={"rev": st0["rev"], "state": st0["state"]},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(save.status_code, 200)

                # CSRF header required
                no_hdr = client.post(
                    "/api/bots/role_switch/unbind",
                    json={"expected_self_id": "100001"},
                )
                self.assertEqual(no_hdr.status_code, 403)

                # Conflict on wrong expected_self_id does not stop bot or change live_reply
                conflict = client.post(
                    "/api/bots/role_switch/unbind",
                    json={"expected_self_id": "999999"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(conflict.status_code, 409)
                still = client.get("/api/bots/role_switch/state").json()
                self.assertTrue(still["bot"]["active"])
                self.assertTrue(still["state"]["live_reply"])

                # Valid unbind
                with (
                    patch("relic.platforms.onebot.provisioning._user_systemd", return_value=False),
                    patch(
                        "relic.platforms.onebot.provisioning._terminate_instance_pids",
                        return_value=[],
                    ),
                ):
                    unbind = client.post(
                        "/api/bots/role_switch/unbind",
                        json={"expected_self_id": "100001"},
                        headers=MUT_HEADERS,
                    )
                self.assertEqual(unbind.status_code, 200)
                body = unbind.json()
                self.assertTrue(body["ok"])
                self.assertEqual(body["previous_self_id"], "100001")
                self.assertFalse(body["live_reply"])
                self.assertTrue(body["safety_engaged"])

                # State reflects unbound + paused + safety lock on + groups preserved
                after = client.get("/api/bots/role_switch/state").json()
                self.assertEqual(after["bot"]["self_id"], "")
                self.assertFalse(after["bot"]["active"])
                self.assertEqual(after["bot"]["status"], "已解绑账号")
                self.assertFalse(after["state"]["live_reply"])
                self.assertEqual(after["state"]["enabled_groups"], ["888888"])
                self.assertEqual(after["rev"], body["rev"])

                # Second unbind returns 400
                again = client.post(
                    "/api/bots/role_switch/unbind",
                    json={},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(again.status_code, 400)

                # groups/sync while unbound does not call offline fetch_group_list
                sync = client.post("/api/bots/role_switch/groups/sync", json={}, headers=MUT_HEADERS)
                self.assertEqual(sync.status_code, 502)
                fake_napcat.fetch_group_list.assert_not_awaited()

                # quick-login now allows new QQ 200002
                ql = client.post(
                    "/api/bots/role_switch/napcat/quick-login",
                    json={"uin": "200002"},
                    headers=MUT_HEADERS,
                )
                self.assertEqual(ql.status_code, 200)

                # Explicit /connect restarts active flag
                conn = client.post("/api/bots/role_switch/connect", json={}, headers=MUT_HEADERS)
                self.assertEqual(conn.status_code, 200)
                self.assertTrue(conn.json()["active"])
                self.assertFalse(conn.json()["account_unbound"])

                # P1 #4: Stale connection form with pre-unbind config_rev gets 409 and cannot re-bind old QQ
                stale_form = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "role_switch",
                        "name": "换号角色",
                        "ws_url": "ws://127.0.0.1:18830",
                        "http_url": "http://127.0.0.1:18831",
                        "webui_url": "http://127.0.0.1:6230",
                        "self_id": "100001",
                        "expected_config_rev": st0["bot"]["config_rev"],
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(stale_form.status_code, 409)
                self.assertEqual(client.get("/api/bots/role_switch/state").json()["bot"]["self_id"], "")

                # Updating connection with fresh config_rev and new self_id binds 200002 cleanly
                rebind = client.post(
                    "/api/bots",
                    json={
                        "bot_id": "role_switch",
                        "name": "换号角色",
                        "ws_url": "ws://127.0.0.1:18830",
                        "http_url": "http://127.0.0.1:18831",
                        "webui_url": "http://127.0.0.1:6230",
                        "self_id": "200002",
                        "expected_config_rev": conn.json()["config_rev"],
                    },
                    headers=MUT_HEADERS,
                )
                self.assertEqual(rebind.status_code, 200)
                final = client.get("/api/bots/role_switch/state").json()
                self.assertEqual(final["bot"]["self_id"], "200002")
                self.assertTrue(final["bot"]["active"])
                # Rules still preserved, safety lock still on until user releases it
                self.assertEqual(final["state"]["enabled_groups"], ["888888"])
                self.assertFalse(final["state"]["live_reply"])


if __name__ == "__main__":
    unittest.main()
