"""Versioned configuration schemas, deterministic migrations, and validation rules."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

SETTINGS_SCHEMA_VERSION = 2
MAX_STICKERS = 800

QQ_ID_RE = re.compile(r"^[1-9][0-9]{4,14}$")
GENERIC_ROOM_ID_RE = re.compile(r"^[a-zA-Z0-9_:@#-][a-zA-Z0-9_:@#.-]{0,63}$")
GENERIC_USER_ID_RE = re.compile(r"^[a-zA-Z0-9_:@.-]{1,64}$")
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")


def default_settings_dict() -> dict[str, Any]:
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "live_reply": False,
        "dry_run_in_observe": False,
        "enabled_groups": [],
        "stickers_enabled": False,
        "stickers": [],
        "persona": "",
        "quiet_hours": [9, 23],
        "proactive_interval": 180,
        "auto_collect": {"enabled": False, "targets": []},
    }


def _require(ok: bool, msg: str = "设置格式有误，请刷新后重试") -> None:
    if not ok:
        raise ValueError(msg)


def _room_id_valid(room_id: str, platform: str) -> bool:
    if not isinstance(room_id, str) or room_id.lower().startswith("private:"):
        return False
    if platform == "onebot_v11":
        return bool(QQ_ID_RE.fullmatch(room_id))
    return bool(GENERIC_ROOM_ID_RE.fullmatch(room_id))


def _strict_bool(value: Any, *, default: bool = False, strict: bool = False, field_name: str = "") -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1"):
            return True
        if norm in ("false", "0", ""):
            return False
    if strict and value is not None:
        raise ValueError(f"Invalid boolean setting for {field_name or 'flag'}: {value!r}")
    return default


def _target_id_valid(user_id: str, platform: str) -> bool:
    if platform == "onebot_v11":
        return bool(QQ_ID_RE.fullmatch(user_id))
    return bool(GENERIC_USER_ID_RE.fullmatch(user_id))


def validate_settings(
    data: Any,
    assets: set[str],
    *,
    platform: str = "onebot_v11",
) -> dict[str, Any]:
    """Strictly validate incoming settings payload and stamp schema_version=2."""
    _require(type(data) is dict)
    allowed_keys = {
        "schema_version",
        "live_reply",
        "dry_run_in_observe",
        "enabled_groups",
        "stickers_enabled",
        "stickers",
        "persona",
        "quiet_hours",
        "proactive_interval",
        "auto_collect",
    }
    _require(set(data.keys()).issubset(allowed_keys))

    live_reply = data.get("live_reply", False)
    _require(type(live_reply) is bool)

    dry_run_in_observe = data.get("dry_run_in_observe", False)
    _require(type(dry_run_in_observe) is bool)

    enabled = data.get("enabled_groups", [])
    _require(type(enabled) is list and len(enabled) <= 500)
    cleaned_groups: list[str] = []
    for g in enabled:
        _require(isinstance(g, str))
        s = g.strip()
        _require(
            _room_id_valid(s, platform),
            "白名单群号格式不正确" if platform == "onebot_v11" else "白名单会话 ID 格式不正确",
        )
        if s not in cleaned_groups:
            cleaned_groups.append(s)

    stickers_enabled = data.get("stickers_enabled", False)
    _require(type(stickers_enabled) is bool)

    stickers = data.get("stickers", [])
    _require(type(stickers) is list and len(stickers) <= MAX_STICKERS)
    ids: set[str] = set()
    labels: set[str] = set()
    cleaned_stickers: list[dict[str, Any]] = []
    for row in stickers:
        _require(type(row) is dict and set(row) == {"id", "text", "on"} and type(row["on"]) is bool)
        key, text = row["id"], row["text"]
        _require(isinstance(key, str) and key in assets and key not in ids)
        _require(isinstance(text, str) and text == text.strip() and 0 < len(text) <= 60)
        _require("\n" not in text and text not in labels)
        _require(not re.search(r"[<>@＠{}\x00-\x09\x0b-\x1f]|https?://", text, re.IGNORECASE))
        ids.add(key)
        labels.add(text)
        cleaned_stickers.append({"id": key, "text": text, "on": row["on"]})

    persona = data.get("persona", "")
    _require(isinstance(persona, str) and len(persona) <= 600)

    quiet = data.get("quiet_hours", [9, 23])
    _require(
        type(quiet) is list
        and len(quiet) == 2
        and all(type(h) is int and 0 <= h <= 24 for h in quiet)
    )

    interval = data.get("proactive_interval", 180)
    _require(
        type(interval) is int and (interval == 0 or 30 <= interval <= 86400),
        "主动插话间隔需为 0（关闭）或 30–86400 秒",
    )

    ac = data.get("auto_collect", {"enabled": False, "targets": []})
    _require(type(ac) is dict and set(ac.keys()) == {"enabled", "targets"})
    _require(type(ac["enabled"]) is bool)
    targets = ac["targets"]
    _require(type(targets) is list and len(targets) <= 20)
    cleaned_targets: list[str] = []
    for t in targets:
        _require(isinstance(t, str))
        s = t.strip()
        _require(
            _target_id_valid(s, platform),
            "自动收集目标必须为合法 QQ 号" if platform == "onebot_v11" else "自动收集目标账号格式不正确",
        )
        if s not in cleaned_targets:
            cleaned_targets.append(s)

    out = {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "live_reply": live_reply,
        "dry_run_in_observe": dry_run_in_observe,
        "enabled_groups": cleaned_groups,
        "stickers_enabled": stickers_enabled,
        "stickers": cleaned_stickers,
        "persona": persona.strip(),
        "quiet_hours": list(quiet),
        "proactive_interval": interval,
        "auto_collect": {"enabled": ac["enabled"], "targets": cleaned_targets},
    }
    data.clear()
    data.update(out)
    return out


def normalize_settings(
    raw_data: Any,
    *,
    platform: str = "onebot_v11",
    strict: bool = False,
) -> dict[str, Any]:
    """Migrate and normalize v0/v1/v2 settings JSON into canonical schema_version=2."""
    base = default_settings_dict()
    if not isinstance(raw_data, dict):
        if strict:
            raise ValueError("Settings payload must be a JSON object")
        return base

    sv = raw_data.get("schema_version")
    if sv is not None:
        if type(sv) is not int or sv < 0:
            if strict:
                raise ValueError(f"Invalid settings schema_version: {sv!r}")
        elif sv > SETTINGS_SCHEMA_VERSION:
            raise RuntimeError(
                f"Settings schema_version {sv} is newer than supported {SETTINGS_SCHEMA_VERSION}"
            )

    base["live_reply"] = _strict_bool(
        raw_data.get("live_reply"), default=False, strict=strict, field_name="live_reply"
    )
    base["dry_run_in_observe"] = _strict_bool(
        raw_data.get("dry_run_in_observe"),
        default=False,
        strict=strict,
        field_name="dry_run_in_observe",
    )
    raw_groups = raw_data.get("enabled_groups")
    if isinstance(raw_groups, list):
        dedup_groups: list[str] = []
        for g in raw_groups:
            s = str(g).strip()
            if _room_id_valid(s, platform) and s not in dedup_groups:
                dedup_groups.append(s)
        base["enabled_groups"] = dedup_groups
    base["stickers_enabled"] = _strict_bool(
        raw_data.get("stickers_enabled"),
        default=False,
        strict=strict,
        field_name="stickers_enabled",
    )
    if isinstance(raw_data.get("stickers"), list):
        base["stickers"] = raw_data["stickers"]
    elif (
        isinstance(raw_data.get("bank"), list)
        and len(raw_data["bank"]) >= 2
        and isinstance(raw_data["bank"][1], list)
    ):
        base["stickers"] = raw_data["bank"][1]
    base["persona"] = str(raw_data.get("persona") or "").strip()[:600]
    qh = raw_data.get("quiet_hours")
    if (
        isinstance(qh, list)
        and len(qh) == 2
        and all(type(h) is int and 0 <= h <= 24 for h in qh)
    ):
        base["quiet_hours"] = list(qh)
    if type(raw_data.get("proactive_interval")) is int:
        iv = raw_data["proactive_interval"]
        base["proactive_interval"] = iv if (iv == 0 or 30 <= iv <= 86400) else 180
    elif isinstance(raw_data.get("profiles"), dict) and isinstance(raw_data["profiles"].get("0"), list):
        legacy_chatty = raw_data["profiles"]["0"][0]
        base["proactive_interval"] = {0: 600, 1: 180, 2: 75}.get(legacy_chatty, 180)
    ac = raw_data.get("auto_collect")
    if isinstance(ac, dict):
        dedup_targets: list[str] = []
        for x in ac.get("targets") or []:
            s = str(x).strip()
            if _target_id_valid(s, platform) and s not in dedup_targets:
                dedup_targets.append(s)
        base["auto_collect"] = {
            "enabled": _strict_bool(
                ac.get("enabled"), default=False, strict=strict, field_name="auto_collect.enabled"
            ),
            "targets": dedup_targets[:20],
        }
    return base


@dataclass(slots=True)
class BotSettings:
    """Typed runtime snapshot of a character's effective settings for a specific chat."""

    rev: int
    enabled: bool
    live_reply: bool
    dry_run_in_observe: bool
    stickers_enabled: bool
    labels: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    persona: str = ""
    persona_memory: str = ""
    quiet_hours: tuple[int, int] = (9, 23)
    proactive_interval: int = 180
    auto_collect_enabled: bool = False
    auto_collect_targets: frozenset[str] = field(default_factory=frozenset)
    tone: str = "语气自然轻松，短句连发像真人在群里聊天。"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "enabled": self.enabled,
            "live_reply": self.live_reply,
            "dry_run_in_observe": self.dry_run_in_observe,
            "stickers_enabled": self.stickers_enabled,
            "labels": dict(self.labels),
            "keys": dict(self.keys),
            "persona": self.persona,
            "persona_memory": self.persona_memory,
            "quiet_hours": self.quiet_hours,
            "proactive_interval": self.proactive_interval,
            "auto_collect_enabled": self.auto_collect_enabled,
            "auto_collect_targets": self.auto_collect_targets,
            "tone": self.tone,
        }


@dataclass(slots=True)
class ApiConfig:
    rev: int = 1
    base_url: str = ""
    api_key: str = ""
    chat_model: str = ""
    vision_model: str = ""
    embedding_model: str = ""
    source: str = "env"

    @property
    def chat_ready(self) -> bool:
        return bool(self.base_url and self.api_key and self.chat_model)

    @property
    def vision_ready(self) -> bool:
        return bool(self.base_url and self.api_key and self.vision_model)

    @property
    def embedding_ready(self) -> bool:
        return bool(self.base_url and self.api_key and self.embedding_model)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "chat_model": self.chat_model,
            "vision_model": self.vision_model,
            "embedding_model": self.embedding_model,
            "source": self.source,
        }


@dataclass(slots=True)
class BotAccountEntry:
    bot_id: str
    name: str
    platform: str = "onebot_v11"
    self_id: str = ""
    ws_url: str = ""
    http_url: str = ""
    access_token: str = ""
    webui_url: str = ""
    webui_token: str = ""
    owner: str | None = None
    active: bool = True
    status: str = "连接中"
    auto_cards_after: int | None = None
    platform_config: dict[str, Any] = field(default_factory=dict)
