"""Resolve opt-in automatic login from the isolated local NapCat instances."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relic.domain.settings import QQ_ID_RE
from relic.platforms.onebot.provisioning import instance_paths
from relic.storage.registry_repo import RegistryRepo


@dataclass(frozen=True)
class LoginPolicy:
    auto: bool = False
    blocked: str = ""


def _config(folder: Path, bot_id: str) -> dict[str, Any]:
    path = instance_paths(bot_id, folder)[3] / "webui.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(cfg, dict):
        raise ValueError("NapCat WebUI 配置无效")
    return cfg


def login_policy(reg: RegistryRepo, entry: dict[str, Any], requested: str = "") -> LoginPolicy:
    """Read the native setting without copying account IDs or secrets into a second store."""
    if entry["platform"] != "onebot_v11":
        return LoginPolicy()
    bid = entry["bot_id"]
    bound = reg.get_bound_account(bid)
    uid = bound or entry.get("self_id") or requested
    try:
        cfg = _config(reg.folder, bid)
        target = cfg.get("autoLoginAccount")
        if target and (target != bound or target != entry.get("self_id") or not QQ_ID_RE.fullmatch(bound)):
            return LoginPolicy(blocked="网关自动登录账号与角色绑定不一致，请检查 NapCat 设置。")
        if uid:
            for other in reg.cards():
                if (other["bot_id"] != bid and other["platform"] == "onebot_v11"
                        and other["self_id"] == uid
                        and _config(reg.folder, other["bot_id"]).get("autoLoginAccount") == uid):
                    return LoginPolicy(blocked="同一 QQ 已由其他角色自动登录。请先关闭该角色的自动登录。")
    except (ValueError, OSError):
        return LoginPolicy(blocked="无法核实本机 NapCat 登录配置，请检查实例文件。")

    # Automatic worker restarts are confined to this role's own local WebUI.
    local = bool(
        target and cfg.get("token") and cfg["token"] == entry.get("webui_token")
        and cfg.get("host") == "127.0.0.1" and isinstance(cfg.get("port"), int)
        and entry.get("webui_url", "").rstrip("/") == f"http://127.0.0.1:{cfg['port']}"
    )
    return LoginPolicy(auto=local)
