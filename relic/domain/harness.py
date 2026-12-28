"""Versioned ACP harness and routing configuration, independent of process execution."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from typing import Any, TypedDict

ROUTING_SLOTS = ("primary", "fast", "backup", "relay", "proactive_gate", "vision")
SLOT_TIMEOUTS = dict(zip(ROUTING_SLOTS, (120, 45, 90, 180, 20, 25)))
HARNESS_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class HarnessEntry(TypedDict):
    id: str
    name: str
    enabled: bool
    transport: str
    command: str
    args: str
    session_mode: str
    session_max_turns: int
    session_idle_sec: int
    max_sessions: int
    web_search_only: bool


class RoutingSlot(TypedDict):
    backend: str
    model: str
    effort: str
    pool: str
    timeout: int


def valid_backend(value: str) -> bool:
    return value in ("", "openai") or (
        value.startswith("acp:") and HARNESS_ID.fullmatch(value[4:]) is not None
    )


def _text(obj: dict, key: str, limit: int, default: str = "") -> str:
    value = obj.get(key, default)
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise ValueError(f"{key} 必须是最多 {limit} 字的单行文本")
    return value.strip()


def _integer(obj: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = obj.get(key, default)
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{key} 必须为 {lo} 至 {hi} 的整数")
    return value


def validate_harness_entry(obj: dict) -> HarnessEntry:
    if not isinstance(obj, dict) or obj.keys() - HarnessEntry.__annotations__.keys():
        raise ValueError("Harness 包含未知字段")
    hid = _text(obj, "id", 32)
    if not HARNESS_ID.fullmatch(hid) or hid != obj["id"]:
        raise ValueError("无效的 Harness ID")
    enabled = obj.get("enabled", False)
    if type(enabled) is not bool or obj.get("transport", "stdio") != "stdio":
        raise ValueError("无效的启用状态或通信方式")
    web_search_only = obj.get("web_search_only", False)
    if type(web_search_only) is not bool:
        raise ValueError("web_search_only 必须为布尔值")
    mode = obj.get("session_mode", "persistent")
    if mode not in ("persistent", "oneshot"):
        raise ValueError("无效的会话模式")
    command = _text(obj, "command", 1024)
    if enabled and not command:
        raise ValueError("启用 Harness 需要填写命令")
    args = _text(obj, "args", 4096)
    shlex.split(args)
    return HarnessEntry(
        id=hid, name=_text(obj, "name", 64, hid), enabled=enabled, transport="stdio",
        command=command, args=args, session_mode=mode, web_search_only=web_search_only,
        session_max_turns=_integer(obj, "session_max_turns", 24, 1, 200),
        session_idle_sec=_integer(obj, "session_idle_sec", 1800, 60, 86400),
        max_sessions=_integer(obj, "max_sessions", 16, 1, 64),
    )


def validate_harness_config(values: dict[str, Any]) -> dict[str, Any]:
    keys = {"version", "rev", "source", "harnesses", "routing", "defaults"}
    if not isinstance(values, dict) or values.keys() - keys or values.get("version", 2) != 2:
        raise ValueError("无效的 Harness 配置或版本")
    source = values.get("source", "panel")
    rev = values.get("rev", 0)
    if source not in ("panel", "env", "disabled") or type(rev) is not int or rev < 0:
        raise ValueError("无效的配置来源或修订号")
    entries = values.get("harnesses", [])
    raw = values.get("routing", {})
    if not isinstance(entries, list) or not isinstance(raw, dict) or raw.keys() - set(ROUTING_SLOTS):
        raise ValueError("无效的 Harness 或路由列表")
    harnesses = [validate_harness_entry(obj) for obj in entries]
    ids = {h["id"] for h in harnesses}
    if len(ids) != len(harnesses):
        raise ValueError("Harness ID 重复")
    routing: dict[str, RoutingSlot] = {}
    for tier, timeout in SLOT_TIMEOUTS.items():
        slot = raw.get(tier, {})
        if not isinstance(slot, dict) or slot.keys() - RoutingSlot.__annotations__.keys():
            raise ValueError(f"{tier} 路由格式有误")
        backend = _text(slot, "backend", 64)
        if not valid_backend(backend) or (backend.startswith("acp:") and backend[4:] not in ids):
            raise ValueError(f"{tier} 路由目标无效")
        routing[tier] = RoutingSlot(
            backend=backend, model=_text(slot, "model", 160), effort=_text(slot, "effort", 40),
            pool=_text(slot, "pool", 80), timeout=_integer(slot, "timeout", timeout, 5, 600),
        )
    defaults = values.get("defaults", {})
    if not isinstance(defaults, dict) or defaults.keys() - ids:
        raise ValueError("默认模型必须属于已配置的 Harness")
    limits = {"gate": 160, "reply": 160, "gate_effort": 40, "reply_effort": 40}
    saved = {}
    for hid, models in defaults.items():
        if not isinstance(models, dict) or models.keys() - limits.keys():
            raise ValueError("Harness 默认模型格式有误")
        saved[hid] = {key: _text(models, key, limit) for key, limit in limits.items()}
    return dict(version=2, rev=rev, source=source, harnesses=harnesses, routing=routing, defaults=saved)


def default_harness_config() -> dict[str, Any]:
    return validate_harness_config({"source": "disabled"})


def harness_from_env(env: Mapping[str, str]) -> dict[str, Any]:
    command = env.get("RELIC_ACP_COMMAND", "").strip()
    if not command:
        return default_harness_config()
    return validate_harness_config({
        "source": "env",
        "harnesses": [{"id": "env", "enabled": True, "command": command,
                       "args": env.get("RELIC_ACP_ARGS", "")}],
        "routing": {"primary": {"backend": "acp:env", "model": env.get("RELIC_ACP_MODEL", ""),
                                "effort": env.get("RELIC_ACP_EFFORT", "")}},
    })


def migrate_legacy_harness_config(raw: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw, dict) and raw.get("version", 1) == 1:
        # Legacy arguments were private CLI protocols. Never execute them as ACP.
        return validate_harness_config({"rev": raw.get("rev", 0), "source": "disabled"})
    return validate_harness_config(raw)
