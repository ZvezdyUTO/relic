"""Shared CLI configuration rules, independent of process execution and storage."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from typing import Any

HARNESS_PRESETS = ("stream_json", "claude", "codex", "gemini", "generic")
_STRING_LIMITS = {
    "binary": 1024,
    "primary_model": 160, "fast_model": 160, "backup_model": 160, "proactive_model": 160,
    "primary_pool": 80, "fast_pool": 80, "backup_pool": 80,
    "extra_args": 4096, "cleanup_args": 4096,
}
_DEFAULTS = {
    **dict.fromkeys(_STRING_LIMITS, ""),
    "enabled": False, "preset": "stream_json", "session_mode": "oneshot", "session_max_turns": 24,
}


def validate_harness_config(values: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(values, dict) or values.keys() - _DEFAULTS.keys() - {"rev", "source"}:
        raise ValueError("Harness 配置包含未知字段")
    if "rev" in values and (type(values["rev"]) is not int or values["rev"] < 0):
        raise ValueError("配置版本无效")
    if values.get("source", "panel") not in ("env", "panel", "disabled"):
        raise ValueError("配置来源无效")
    cfg = {k: values.get(k, default) for k, default in _DEFAULTS.items()}
    if type(cfg["enabled"]) is not bool:
        raise ValueError("enabled 必须为布尔值")
    if cfg["preset"] not in HARNESS_PRESETS:
        raise ValueError("未知的 CLI 预设")
    if cfg["session_mode"] not in ("oneshot", "persistent"):
        raise ValueError("无效的会话模式")
    turns = cfg["session_max_turns"]
    if type(turns) is not int or not 1 <= turns <= 200:
        raise ValueError("会话轮数必须为 1 至 200 的整数")
    for field, limit in _STRING_LIMITS.items():
        value = cfg[field]
        if not isinstance(value, str) or len(value) > limit or not value.isprintable():
            raise ValueError(f"{field} 必须是最多 {limit} 字的单行文本")
        cfg[field] = value.strip()
    for field in ("extra_args", "cleanup_args"):
        try:
            shlex.split(cfg[field])
        except ValueError:
            raise ValueError(f"{field} 的引号或转义不完整") from None
    if cfg["enabled"] and cfg["preset"] in ("generic", "stream_json") and not cfg["binary"]:
        raise ValueError("该预设需要填写可执行命令或路径")
    return cfg


def harness_from_env(env: Mapping[str, str]) -> dict[str, Any]:
    """Keep legacy binary-only configuration and lenient environment defaults."""
    def read(name: str) -> str:
        return env.get("RELIC_HARNESS_" + name, "").strip()

    names = {"binary": "BIN", "extra_args": "ARGS"}
    cfg = {key: read(names.get(key, key.upper())) for key in _STRING_LIMITS}
    preset = read("PRESET").lower()
    configured = bool(preset or cfg["binary"])
    preset = preset or ("generic" if configured else "stream_json")
    mode = read("SESSION_MODE").lower()
    try:
        turns = max(1, min(200, int(float(read("SESSION_MAX_TURNS")))))
    except (ValueError, OverflowError):
        turns = 24
    return {
        **cfg, "source": "env" if configured else "disabled", "rev": 0,
        "enabled": configured and preset in HARNESS_PRESETS,
        "preset": preset if preset in HARNESS_PRESETS else "stream_json",
        "session_mode": "persistent" if mode == "persistent" else "oneshot",
        "session_max_turns": turns,
    }
