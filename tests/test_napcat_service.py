"""Per-role NapCat lifecycle, without accessing a live user manager or QQ account."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relic.platforms.onebot import provisioning as napcat


class TestNapcatService(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "test data"
        self.enterContext(patch.object(napcat, "resolve_napcat_qq_bin", return_value="/opt/QQ/qq"))
        self.enterContext(patch.object(napcat.shutil, "which", side_effect=lambda tool: f"/usr/bin/{tool}"))
        self.enterContext(patch.dict(os.environ, {"INVOCATION_ID": "test", "API_KEY": "not-for-qq"}))
        self.pids = self.enterContext(patch.object(napcat, "find_instance_pids", return_value=[]))
        self.launch = self.enterContext(patch.object(subprocess, "Popen"))
        self.run = self.enterContext(patch.object(napcat, "_systemd"))

    def restart(self, **kwargs):
        return napcat.restart_napcat_instance("Role_A", data_dir=self.data, **kwargs)

    def test_scoped_restart_stops_supervisor_and_does_not_inherit_environment(self) -> None:
        home, work = napcat.instance_paths("role_a", self.data)[1:3]
        prefix = napcat._unit_prefix("role_a", work)
        self.assertNotEqual(prefix, napcat._unit_prefix("role_a", self.data / "other"))
        self.assertNotEqual(prefix, napcat._unit_prefix("role_b", work))
        self.run.side_effect = [
            "LoadState=loaded\nTransient=yes", "LoadState=not-found\nTransient=no", "", "", "830",
        ]
        result = self.restart(webui_url="http://127.0.0.1:6200")
        unit = prefix + ".service"
        self.assertEqual(result["started_pid"], 830)
        self.assertEqual(result["systemd_unit"], unit)
        show, scope, stop, launch, pid = [c.args for c in self.run.call_args_list]
        self.assertIn(unit, show)
        self.assertEqual(stop, ("systemctl", "--user", "stop", unit))
        self.assertIn(prefix + ".scope", scope)
        self.assertIn(unit, pid)
        self.assertEqual(launch[:2], ("systemd-run", "--user"))
        for arg in (f"--unit={unit}", "--collect", "--property=Restart=on-failure",
                    "--property=UMask=0077", f"--working-directory={work}",
                    f"HOME={home}", "NAPCAT_WEBUI_PREFERRED_PORT=6200",
                    f"--user-data-dir={home}/.config/QQ"):
            self.assertIn(arg, launch)
        self.assertEqual(launch[launch.index("--") + 1:][:2], ("/usr/bin/env", "-i"))
        for secret in ("not-for-qq", result["access_token"], result["webui_token"]):
            self.assertNotIn(secret, str(launch))
        self.launch.assert_not_called()

    def test_manager_error_never_falls_back_to_a_service_child(self) -> None:
        self.run.side_effect = ["LoadState=not-found", "LoadState=not-found", ValueError("failed")]
        with self.assertRaisesRegex(ValueError, "failed"):
            self.restart()
        self.launch.assert_not_called()

    def test_remote_endpoint_and_foreign_unit_rejected_before_process_cleanup(self) -> None:
        with self.assertRaisesRegex(ValueError, "本机"):
            self.restart(ws_url="ws://example.org:3456")
        self.run.assert_not_called()
        self.run.return_value = "LoadState=loaded\nTransient=no"
        with self.assertRaisesRegex(ValueError, "同名服务"):
            self.restart()
        self.run.assert_called_once()
        self.pids.assert_not_called()
        self.launch.assert_not_called()

    def test_invalid_main_pid_is_not_reported_as_success(self) -> None:
        self.run.side_effect = ["LoadState=not-found", "LoadState=not-found", "", "0"]
        with self.assertRaisesRegex(ValueError, "启动失败"):
            self.restart()
        self.launch.assert_not_called()

    def test_live_migration_scope_stopped_before_replacement(self) -> None:
        self.run.side_effect = ["LoadState=not-found", "Transient=yes", "", "", "400"]
        result = self.restart()
        self.assertEqual(self.run.call_args_list[2].args, (
            "systemctl", "--user", "stop", result["systemd_unit"].removesuffix(".service") + ".scope",
        ))

    def test_without_user_manager_keeps_sanitized_standalone_launch(self) -> None:
        self.launch.return_value.pid = 456
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.data)}, clear=True):
            result = self.restart()
        self.run.assert_not_called()
        self.assertEqual(result["started_pid"], 456)
        self.assertEqual(result["systemd_unit"], "")
        self.assertTrue(self.launch.call_args.kwargs["start_new_session"])
        self.assertEqual(self.launch.call_args.kwargs["env"]["HOME"],
                         str(napcat.instance_paths("role_a", self.data)[1]))
