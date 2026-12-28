"""Versioned configuration schemas, deterministic migrations, and validation rules."""

from __future__ import annotations

import os
import re
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relic.domain.harness import valid_backend
from relic.domain.models import TEXT_AVOID_RECENT_COUNT, TEXT_AVOID_SECONDS

SETTINGS_SCHEMA_VERSION = 2
REPLY_MODES = ("corpus", "ai")
DEFAULT_REPLY_MODE = "corpus"
PERSONA_MAX_LENGTH = 4000
HARNESS_WORKSPACE_MAX_LENGTH = 512
MAX_STICKERS = 800
MAX_BUBBLE_DELAY_SECONDS = 60.0
MAX_PROACTIVE_INTERVAL_SECONDS = 604800
DEFAULT_BUBBLE_DELAY_RANGE = (10.0, 20.0)
POKE_SCOPES = ("per_user", "per_room")
POKE_OVERFLOW_MODES = ("clamp", "loop", "silent")
MAX_POKE_RESET_SECONDS = 604800
MAX_POKE_STEPS = 20
MAX_POKE_PRESET_LENGTH = 200

QQ_ID_RE = re.compile(r"^[1-9][0-9]{4,14}$")
GENERIC_ROOM_ID_RE = re.compile(r"^[a-zA-Z0-9_:@#-][a-zA-Z0-9_:@#.-]{0,63}$")
GENERIC_USER_ID_RE = re.compile(r"^[a-zA-Z0-9_:@.-]{1,64}$")
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")


def default_reply_policy_dict() -> dict[str, Any]:
    return {
        "bubble_range": [2, 5],
        "bubble_delay_range": list(DEFAULT_BUBBLE_DELAY_RANGE),
        "text_cooldown_sec": TEXT_AVOID_SECONDS,
        "text_avoid_recent_count": TEXT_AVOID_RECENT_COUNT,
        "direct_reply_prob": 1.0,
        "hourly_chat_turns": 15,
        "hourly_proactive_turns": 6,
        "hourly_global_turns": 60,
        "hourly_chat_bubbles": 45,
        "hourly_direct_exempt": False,
        "mention_suppress_enabled": True,
        "mention_suppress_window_min": 60,
        "mention_suppress_threshold": 3,
        "mention_suppress_strength": 0.5,
        "rate_limit_notice": "",
    }


def compute_mention_suppression(
    mentions: int,
    base_interval: int,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute dynamic proactive interval multiplier & pass probability under high @-mention load."""
    pol = policy or {}
    enabled = bool(pol.get("mention_suppress_enabled", True))
    threshold = max(1, int(pol.get("mention_suppress_threshold", 3)))
    strength = max(0.1, float(pol.get("mention_suppress_strength", 0.5)))
    window_min = max(5, int(pol.get("mention_suppress_window_min", 60)))
    m = max(0, int(mentions))
    if not enabled or base_interval <= 0 or m < threshold:
        return {
            "active": False,
            "mentions": m,
            "threshold": threshold,
            "window_min": window_min,
            "multiplier": 1.0,
            "effective_interval": base_interval,
            "proactive_pass_prob": 1.0,
        }
    excess = m - threshold + 1
    multiplier = min(8.0, round(1.0 + excess * strength, 4))
    cap = max(MAX_PROACTIVE_INTERVAL_SECONDS, base_interval)
    effective_interval = min(cap, int(round(base_interval * multiplier)))
    proactive_pass_prob = round(1.0 / multiplier, 4)
    return {
        "active": True,
        "mentions": m,
        "threshold": threshold,
        "window_min": window_min,
        "multiplier": multiplier,
        "effective_interval": effective_interval,
        "proactive_pass_prob": proactive_pass_prob,
    }


def effective_reply_policy(
    base_policy: dict[str, Any] | None,
    group_policies: dict[str, dict[str, Any]] | None,
    chat: str,
    base_proactive_interval: int,
) -> tuple[dict[str, Any], int]:
    """Resolve effective reply_policy and proactive_interval for a specific chat."""
    merged = default_reply_policy_dict()
    if isinstance(base_policy, dict):
        merged.update(base_policy)
    eff_interval = int(base_proactive_interval)
    ov = (group_policies or {}).get(str(chat))
    if isinstance(ov, dict):
        for k, v in ov.items():
            if v is None:
                continue
            if k == "proactive_interval":
                eff_interval = int(v)
            elif k in merged:
                merged[k] = v
    for key in ("bubble_range", "bubble_delay_range"):
        merged[key] = list(merged[key])
    return merged, eff_interval


def default_bot_peers_dict() -> dict[str, Any]:
    return {
        "accounts": [],
        "hourly_limit": 3,
        "cooldown_sec": 300,
    }


def default_poke_policy_dict() -> dict[str, Any]:
    return {
        "enabled": False,
        "scope": "per_user",
        "reset_sec": 300,
        "overflow_mode": "clamp",
        "steps": [],
    }


def effective_poke_policy(
    base_poke: dict[str, Any] | None,
    group_policies: dict[str, dict[str, Any]] | None,
    chat: str,
) -> dict[str, Any]:
    """Resolve effective poke_policy for a specific chat (per-group override or global default)."""
    ov = (group_policies or {}).get(str(chat))
    src = ov.get("poke_policy") if isinstance(ov, dict) and isinstance(ov.get("poke_policy"), dict) else base_poke
    merged = default_poke_policy_dict()
    if isinstance(src, dict):
        merged["enabled"] = bool(src.get("enabled", False))
        scope = src.get("scope")
        if scope in POKE_SCOPES:
            merged["scope"] = scope
        reset_sec = src.get("reset_sec")
        if type(reset_sec) is int and 0 <= reset_sec <= MAX_POKE_RESET_SECONDS:
            merged["reset_sec"] = reset_sec
        overflow = src.get("overflow_mode")
        if overflow in POKE_OVERFLOW_MODES:
            merged["overflow_mode"] = overflow
        steps = src.get("steps")
        if isinstance(steps, list):
            merged["steps"] = [
                {
                    "preset_text": str(st.get("preset_text") or "").strip()[:MAX_POKE_PRESET_LENGTH],
                    "call_model": bool(st.get("call_model", False)),
                    "poke_back": bool(st.get("poke_back", False)),
                }
                for st in steps[:MAX_POKE_STEPS]
                if isinstance(st, dict)
            ]
    return merged


def default_settings_dict() -> dict[str, Any]:
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "reply_mode": DEFAULT_REPLY_MODE,
        "allow_harness_tools": False,
        "harness_workspace": "",
        "live_reply": False,
        "dry_run_in_observe": False,
        "enabled_groups": [],
        "private_chat": {"enabled": False, "whitelist": []},
        "stickers_enabled": False,
        "stickers": [],
        "persona": "",
        "quiet_hours": [9, 23],
        "proactive_interval": 180,
        "auto_collect": {"enabled": False, "targets": []},
        "bot_peers": default_bot_peers_dict(),
        "reply_policy": default_reply_policy_dict(),
        "poke_policy": default_poke_policy_dict(),
        "group_policies": {},
    }


def _validate_workspace_path(val: Any, *, strict: bool = True) -> str:
    if val is None:
        return ""
    if not isinstance(val, str):
        if strict:
            raise ValueError("工作目录必须是文本路径")
        return ""
    s = val.strip()
    if not s:
        return ""
    if len(s) > HARNESS_WORKSPACE_MAX_LENGTH or not s.isprintable():
        if strict:
            raise ValueError(f"工作目录路径不能超过 {HARNESS_WORKSPACE_MAX_LENGTH} 字符且不得包含控制字符")
        return ""
    if not os.path.isabs(s) or any(part == ".." for part in Path(s).parts):
        if strict:
            raise ValueError("工作目录必须是绝对路径，且不能包含 .. 上级目录跳转")
        return ""
    return s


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


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _valid_proactive_interval(value: Any) -> bool:
    return type(value) is int and (value == 0 or 30 <= value <= MAX_PROACTIVE_INTERVAL_SECONDS)


def _validate_bubble_range(val: Any) -> list[int]:
    _require(
        type(val) is list
        and len(val) == 2
        and all(type(x) is int for x in val)
        and 1 <= val[0] <= val[1] <= 8,
        "连发条数范围需为 1–8 的整数，且最小值不大于最大值",
    )
    return [int(val[0]), int(val[1])]


def _validate_bubble_delay_range(val: Any) -> list[float]:
    _require(
        isinstance(val, (list, tuple))
        and len(val) == 2
        and all(_is_number(x) for x in val)
        and 0.0 <= val[0] <= val[1] <= MAX_BUBBLE_DELAY_SECONDS,
        f"连发句间间隔需在 0–{int(MAX_BUBBLE_DELAY_SECONDS)} 秒之间，且最小值不大于最大值",
    )
    return [round(float(x), 2) for x in val]


_TEXT_COOLDOWN_LIMITS = {
    "text_cooldown_sec": (30 * 86400, "原话复用冷却秒数"),
    "text_avoid_recent_count": (1000, "原话避重条数"),
}


def _text_cooldown_fields(raw: dict[str, Any], *, strict: bool, group: bool = False) -> dict[str, int]:
    fields = {}
    for key, (limit, label) in _TEXT_COOLDOWN_LIMITS.items():
        if key not in raw or (group and raw[key] is None):
            continue
        value = raw[key]
        if type(value) is int and 0 <= value <= limit:
            fields[key] = value
        elif strict:
            raise ValueError(f"{'分群' if group else ''}{label}需为 0–{limit} 的整数")
    return fields


def _validate_reply_policy(raw: Any) -> dict[str, Any]:
    base = default_reply_policy_dict()
    if raw is None:
        return base
    _require(type(raw) is dict, "回复策略格式有误")
    _require(set(raw.keys()).issubset(set(base.keys())), "回复策略包含未知字段")
    out = dict(base)
    out.update(_text_cooldown_fields(raw, strict=True))
    if "bubble_range" in raw:
        out["bubble_range"] = _validate_bubble_range(raw["bubble_range"])
    if "bubble_delay_range" in raw:
        out["bubble_delay_range"] = _validate_bubble_delay_range(raw["bubble_delay_range"])
    if "direct_reply_prob" in raw:
        p = raw["direct_reply_prob"]
        _require(_is_number(p) and 0.0 <= float(p) <= 1.0, "被 @ 回复概率需在 0–1 之间")
        out["direct_reply_prob"] = round(float(p), 4)
    if "hourly_chat_turns" in raw:
        v = raw["hourly_chat_turns"]
        _require(type(v) is int and 0 <= v <= 1000, "单群每小时回复轮数上限需为 0–1000 的整数")
        out["hourly_chat_turns"] = v
    if "hourly_proactive_turns" in raw:
        v = raw["hourly_proactive_turns"]
        _require(type(v) is int and 0 <= v <= 1000, "单群每小时主动插话上限需为 0–1000 的整数")
        out["hourly_proactive_turns"] = v
    if "hourly_global_turns" in raw:
        v = raw["hourly_global_turns"]
        _require(type(v) is int and 0 <= v <= 5000, "全角色每小时回复轮数上限需为 0–5000 的整数")
        out["hourly_global_turns"] = v
    if "hourly_chat_bubbles" in raw:
        v = raw["hourly_chat_bubbles"]
        _require(type(v) is int and 0 <= v <= 3000, "单群每小时消息条数上限需为 0–3000 的整数")
        out["hourly_chat_bubbles"] = v
    if "hourly_direct_exempt" in raw:
        _require(type(raw["hourly_direct_exempt"]) is bool, "被 @ 豁免小时上限开关须为布尔值")
        out["hourly_direct_exempt"] = raw["hourly_direct_exempt"]
    if "mention_suppress_enabled" in raw:
        _require(type(raw["mention_suppress_enabled"]) is bool, "高频 @ 动态抑频开关须为布尔值")
        out["mention_suppress_enabled"] = raw["mention_suppress_enabled"]
    if "mention_suppress_window_min" in raw:
        v = raw["mention_suppress_window_min"]
        _require(type(v) is int and 5 <= v <= 360, "动态抑频统计窗口需为 5–360 分钟")
        out["mention_suppress_window_min"] = v
    if "mention_suppress_threshold" in raw:
        v = raw["mention_suppress_threshold"]
        _require(type(v) is int and 1 <= v <= 50, "动态抑频触发阈值需为 1–50 次")
        out["mention_suppress_threshold"] = v
    if "mention_suppress_strength" in raw:
        v = raw["mention_suppress_strength"]
        _require(_is_number(v) and 0.1 <= float(v) <= 3.0, "动态抑频衰减强度需在 0.1–3.0 之间")
        out["mention_suppress_strength"] = round(float(v), 4)
    if "rate_limit_notice" in raw:
        val = raw["rate_limit_notice"]
        _require(isinstance(val, str) and len(val.strip()) <= 200, "限流提示文案须为不超过 200 字的文本")
        out["rate_limit_notice"] = val.strip()
    return out


_MODEL_FIELDS = {
    "model_backend": 64, "model_id": 160, "gate_model_id": 160, "model_effort": 40,
    "gate_model_effort": 40, "model_fallback": 4, "model_session": 6,
}


def _model_fields(ov: dict[str, Any], *, strict: bool) -> dict[str, str]:
    fields = {}
    for key, limit in _MODEL_FIELDS.items():
        value = ov.get(key, "")
        if value is None:
            continue
        if not (isinstance(value, str) and len(value) <= limit and value.isprintable()
                and (key != "model_backend" or valid_backend(value))
                and (key != "model_fallback" or value in ("", "none"))
                and (key != "model_session" or value in ("", "resume"))):
            if strict:
                raise ValueError(f"分群模型配置 {key} 无效")
            continue
        if value.strip():
            fields[key] = value.strip()
    if "model_fallback" in fields and not fields.get("model_backend", "").startswith("acp:"):
        if strict:
            raise ValueError("禁止降级时须指定 ACP Harness")
        fields.pop("model_fallback")
    if "model_session" in fields and fields.get("model_fallback") != "none":
        if strict:
            raise ValueError("固定续接会话须指定 ACP Harness 并禁止降级")
        fields.pop("model_session")
    return fields


def replace_chat_models(policy: dict[str, Any], override: dict[str, str]) -> dict[str, Any]:
    """Replace only the model fields, preserving independent group rules."""
    if not isinstance(override, dict) or override.keys() - _MODEL_FIELDS.keys():
        raise ValueError("分群模型配置包含无效字段")
    other = {k: v for k, v in policy.items() if k not in _MODEL_FIELDS}
    return {**other, **_model_fields(override, strict=True)}


def effective_chat_model_override(
    group_policies: dict[str, dict[str, Any]] | None, chat: str,
) -> dict[str, str] | None:
    return _model_fields((group_policies or {}).get(str(chat), {}), strict=False) or None


_POKE_STEP_KEYS = frozenset({"preset_text", "call_model", "poke_back"})
_POKE_POLICY_KEYS = frozenset({"enabled", "scope", "reset_sec", "overflow_mode", "steps"})


def _validate_poke_policy(raw: Any, *, group: bool = False) -> dict[str, Any]:
    prefix = "分群" if group else ""
    if raw is None:
        return default_poke_policy_dict()
    _require(type(raw) is dict, f"{prefix}被戳反应配置格式有误")
    _require(set(raw.keys()).issubset(_POKE_POLICY_KEYS), f"{prefix}被戳反应配置包含未知字段")
    out = default_poke_policy_dict()
    if "enabled" in raw:
        _require(type(raw["enabled"]) is bool, f"{prefix}被戳反应开关须为布尔值")
        out["enabled"] = raw["enabled"]
    if "scope" in raw:
        _require(isinstance(raw["scope"], str) and raw["scope"] in POKE_SCOPES, f"{prefix}被戳计数范围须为 per_user 或 per_room")
        out["scope"] = raw["scope"]
    if "reset_sec" in raw:
        rs = raw["reset_sec"]
        _require(
            type(rs) is int and 0 <= rs <= MAX_POKE_RESET_SECONDS,
            f"{prefix}被戳计数重置时间需为 0–{MAX_POKE_RESET_SECONDS} 秒的整数",
        )
        out["reset_sec"] = rs
    if "overflow_mode" in raw:
        _require(
            isinstance(raw["overflow_mode"], str) and raw["overflow_mode"] in POKE_OVERFLOW_MODES,
            f"{prefix}超过最大档位行为须为 clamp、loop 或 silent",
        )
        out["overflow_mode"] = raw["overflow_mode"]
    if "steps" in raw:
        steps = raw["steps"]
        _require(type(steps) is list and len(steps) <= MAX_POKE_STEPS, f"{prefix}被戳反应档位最多 {MAX_POKE_STEPS} 条")
        cleaned_steps: list[dict[str, Any]] = []
        for step in steps:
            _require(type(step) is dict and set(step.keys()).issubset(_POKE_STEP_KEYS), f"{prefix}被戳反应档位格式有误")
            preset = step.get("preset_text", "")
            _require(isinstance(preset, str), f"{prefix}被戳预定消息必须是文本")
            preset_clean = preset.strip()
            _require(
                len(preset_clean) <= MAX_POKE_PRESET_LENGTH
                and not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", preset_clean),
                f"{prefix}被戳预定消息不能超过 {MAX_POKE_PRESET_LENGTH} 字且不得包含控制字符",
            )
            call_model = step.get("call_model", False)
            poke_back = step.get("poke_back", False)
            _require(type(call_model) is bool, f"{prefix}被戳请求模型开关须为布尔值")
            _require(type(poke_back) is bool, f"{prefix}被戳戳回去开关须为布尔值")
            cleaned_steps.append(
                {
                    "preset_text": preset_clean,
                    "call_model": call_model,
                    "poke_back": poke_back,
                }
            )
        out["steps"] = cleaned_steps
    return out


def _normalize_poke_policy(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    out = default_poke_policy_dict()
    if not isinstance(raw, dict):
        return out
    if "enabled" in raw:
        out["enabled"] = _strict_bool(
            raw.get("enabled"), default=False, strict=strict, field_name="poke_policy.enabled"
        )
    scope = raw.get("scope")
    if isinstance(scope, str) and scope in POKE_SCOPES:
        out["scope"] = scope
    rs = raw.get("reset_sec")
    if type(rs) is int and 0 <= rs <= MAX_POKE_RESET_SECONDS:
        out["reset_sec"] = rs
    ov = raw.get("overflow_mode")
    if isinstance(ov, str) and ov in POKE_OVERFLOW_MODES:
        out["overflow_mode"] = ov
    raw_steps = raw.get("steps")
    if isinstance(raw_steps, list):
        cleaned: list[dict[str, Any]] = []
        for step in raw_steps[:MAX_POKE_STEPS]:
            if not isinstance(step, dict):
                continue
            preset = step.get("preset_text", "")
            preset_clean = (
                re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", preset).strip()[:MAX_POKE_PRESET_LENGTH]
                if isinstance(preset, str)
                else ""
            )
            cleaned.append(
                {
                    "preset_text": preset_clean,
                    "call_model": _strict_bool(
                        step.get("call_model"), default=False, strict=strict, field_name="poke_policy.steps.call_model"
                    ),
                    "poke_back": _strict_bool(
                        step.get("poke_back"), default=False, strict=strict, field_name="poke_policy.steps.poke_back"
                    ),
                }
            )
        out["steps"] = cleaned
    return out


GROUP_POLICY_ALLOWED_KEYS = {
    *_MODEL_FIELDS,
    *_TEXT_COOLDOWN_LIMITS,
    "proactive_interval",
    "bubble_range",
    "bubble_delay_range",
    "direct_reply_prob",
    "hourly_chat_turns",
    "hourly_proactive_turns",
    "hourly_chat_bubbles",
    "hourly_direct_exempt",
    "mention_suppress_enabled",
    "rate_limit_notice",
    "poke_policy",
}


def _validate_group_policies(raw: Any, platform: str) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    _require(type(raw) is dict and len(raw) <= 500, "分群策略覆写格式有误")
    cleaned: dict[str, dict[str, Any]] = {}
    for gid, ov in raw.items():
        _require(isinstance(gid, str))
        s = gid.strip()
        _require(_room_id_valid(s, platform), "分群策略中的会话 ID 格式不正确")
        _require(type(ov) is dict and set(ov.keys()).issubset(GROUP_POLICY_ALLOWED_KEYS), "分群策略包含未知字段")
        item: dict[str, Any] = _model_fields(ov, strict=True)
        item.update(_text_cooldown_fields(ov, strict=True, group=True))
        if "proactive_interval" in ov and ov["proactive_interval"] is not None:
            iv = ov["proactive_interval"]
            _require(_valid_proactive_interval(iv), f"分群主动插话间隔需为 0 或 30–{MAX_PROACTIVE_INTERVAL_SECONDS} 秒")
            item["proactive_interval"] = iv
        if "bubble_range" in ov and ov["bubble_range"] is not None:
            item["bubble_range"] = _validate_bubble_range(ov["bubble_range"])
        if ov.get("bubble_delay_range") is not None:
            item["bubble_delay_range"] = _validate_bubble_delay_range(ov["bubble_delay_range"])
        if "direct_reply_prob" in ov and ov["direct_reply_prob"] is not None:
            p = ov["direct_reply_prob"]
            _require(_is_number(p) and 0.0 <= float(p) <= 1.0, "分群被 @ 回复概率需在 0–1 之间")
            item["direct_reply_prob"] = round(float(p), 4)
        if "hourly_chat_turns" in ov and ov["hourly_chat_turns"] is not None:
            v = ov["hourly_chat_turns"]
            _require(type(v) is int and 0 <= v <= 1000, "分群每小时回复轮数上限需为 0–1000 的整数")
            item["hourly_chat_turns"] = v
        if "hourly_proactive_turns" in ov and ov["hourly_proactive_turns"] is not None:
            v = ov["hourly_proactive_turns"]
            _require(type(v) is int and 0 <= v <= 1000, "分群每小时主动插话上限需为 0–1000 的整数")
            item["hourly_proactive_turns"] = v
        if "hourly_chat_bubbles" in ov and ov["hourly_chat_bubbles"] is not None:
            v = ov["hourly_chat_bubbles"]
            _require(type(v) is int and 0 <= v <= 3000, "分群每小时消息条数上限需为 0–3000 的整数")
            item["hourly_chat_bubbles"] = v
        if "hourly_direct_exempt" in ov and ov["hourly_direct_exempt"] is not None:
            _require(type(ov["hourly_direct_exempt"]) is bool, "分群被 @ 豁免开关须为布尔值")
            item["hourly_direct_exempt"] = ov["hourly_direct_exempt"]
        if "mention_suppress_enabled" in ov and ov["mention_suppress_enabled"] is not None:
            _require(type(ov["mention_suppress_enabled"]) is bool, "分群动态抑频开关须为布尔值")
            item["mention_suppress_enabled"] = ov["mention_suppress_enabled"]
        if "rate_limit_notice" in ov and ov["rate_limit_notice"] is not None:
            val = ov["rate_limit_notice"]
            _require(isinstance(val, str) and len(val.strip()) <= 200, "分群限流提示文案须为不超过 200 字的文本")
            item["rate_limit_notice"] = val.strip()
        if "poke_policy" in ov and ov["poke_policy"] is not None:
            item["poke_policy"] = _validate_poke_policy(ov["poke_policy"], group=True)
        if item:
            cleaned[s] = item
    return cleaned


def _normalize_reply_policy(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    base = default_reply_policy_dict()
    if not isinstance(raw, dict):
        return base
    base.update(_text_cooldown_fields(raw, strict=strict))
    if isinstance(raw.get("bubble_range"), list) and len(raw["bubble_range"]) == 2:
        a, b = raw["bubble_range"]
        if type(a) is int and type(b) is int and 1 <= a <= b <= 8:
            base["bubble_range"] = [a, b]
    if "bubble_delay_range" in raw:
        with suppress(ValueError):
            base["bubble_delay_range"] = _validate_bubble_delay_range(raw["bubble_delay_range"])
    if _is_number(raw.get("direct_reply_prob")):
        p = float(raw["direct_reply_prob"])
        if 0.0 <= p <= 1.0:
            base["direct_reply_prob"] = round(p, 4)
    for k, hi in (
        ("hourly_chat_turns", 1000),
        ("hourly_proactive_turns", 1000),
        ("hourly_global_turns", 5000),
        ("hourly_chat_bubbles", 3000),
    ):
        v = raw.get(k)
        if type(v) is int and 0 <= v <= hi:
            base[k] = v
    if "hourly_direct_exempt" in raw:
        base["hourly_direct_exempt"] = _strict_bool(
            raw.get("hourly_direct_exempt"),
            default=False,
            strict=strict,
            field_name="reply_policy.hourly_direct_exempt",
        )
    if "mention_suppress_enabled" in raw:
        base["mention_suppress_enabled"] = _strict_bool(
            raw.get("mention_suppress_enabled"),
            default=True,
            strict=strict,
            field_name="reply_policy.mention_suppress_enabled",
        )
    w = raw.get("mention_suppress_window_min")
    if type(w) is int and 5 <= w <= 360:
        base["mention_suppress_window_min"] = w
    th = raw.get("mention_suppress_threshold")
    if type(th) is int and 1 <= th <= 50:
        base["mention_suppress_threshold"] = th
    st = raw.get("mention_suppress_strength")
    if _is_number(st) and 0.1 <= float(st) <= 3.0:
        base["mention_suppress_strength"] = round(float(st), 4)
    rln = raw.get("rate_limit_notice")
    if isinstance(rln, str):
        base["rate_limit_notice"] = rln.strip()[:200]
    return base


def _normalize_group_policies(raw: Any, *, platform: str, strict: bool = False) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for gid, ov in raw.items():
        s = str(gid).strip()
        if not _room_id_valid(s, platform) or not isinstance(ov, dict):
            continue
        item: dict[str, Any] = _model_fields(ov, strict=strict)
        item.update(_text_cooldown_fields(ov, strict=strict, group=True))
        if _valid_proactive_interval(ov.get("proactive_interval")):
            item["proactive_interval"] = ov["proactive_interval"]
        if isinstance(ov.get("bubble_range"), list) and len(ov["bubble_range"]) == 2:
            a, b = ov["bubble_range"]
            if type(a) is int and type(b) is int and 1 <= a <= b <= 8:
                item["bubble_range"] = [a, b]
        if ov.get("bubble_delay_range") is not None:
            with suppress(ValueError):
                item["bubble_delay_range"] = _validate_bubble_delay_range(ov["bubble_delay_range"])
        if _is_number(ov.get("direct_reply_prob")):
            p = float(ov["direct_reply_prob"])
            if 0.0 <= p <= 1.0:
                item["direct_reply_prob"] = round(p, 4)
        for k, hi in (
            ("hourly_chat_turns", 1000),
            ("hourly_proactive_turns", 1000),
            ("hourly_chat_bubbles", 3000),
        ):
            v = ov.get(k)
            if type(v) is int and 0 <= v <= hi:
                item[k] = v
        if "hourly_direct_exempt" in ov and ov["hourly_direct_exempt"] is not None:
            item["hourly_direct_exempt"] = _strict_bool(
                ov["hourly_direct_exempt"],
                default=False,
                strict=strict,
                field_name=f"group_policies.{s}.hourly_direct_exempt",
            )
        if "mention_suppress_enabled" in ov and ov["mention_suppress_enabled"] is not None:
            item["mention_suppress_enabled"] = _strict_bool(
                ov["mention_suppress_enabled"],
                default=True,
                strict=strict,
                field_name=f"group_policies.{s}.mention_suppress_enabled",
            )
        if isinstance(ov.get("rate_limit_notice"), str):
            item["rate_limit_notice"] = ov["rate_limit_notice"].strip()[:200]
        if isinstance(ov.get("poke_policy"), dict):
            item["poke_policy"] = _normalize_poke_policy(ov["poke_policy"], strict=strict)
        if item:
            out[s] = item
    return out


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
        "reply_mode",
        "allow_harness_tools",
        "harness_workspace",
        "live_reply",
        "dry_run_in_observe",
        "enabled_groups",
        "private_chat",
        "stickers_enabled",
        "stickers",
        "persona",
        "quiet_hours",
        "proactive_interval",
        "auto_collect",
        "bot_peers",
        "reply_policy",
        "poke_policy",
        "group_policies",
    }
    _require(set(data.keys()).issubset(allowed_keys))

    reply_mode = data.get("reply_mode", DEFAULT_REPLY_MODE)
    _require(isinstance(reply_mode, str) and reply_mode in REPLY_MODES, "回复模式须为 corpus 或 ai")

    allow_harness_tools = data.get("allow_harness_tools", False)
    _require(type(allow_harness_tools) is bool, "Harness 工具权限开关须为布尔值")

    harness_workspace = _validate_workspace_path(data.get("harness_workspace", ""), strict=True)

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
    _require(
        isinstance(persona, str) and len(persona) <= PERSONA_MAX_LENGTH,
        f"人设长度不能超过 {PERSONA_MAX_LENGTH} 字",
    )

    quiet = data.get("quiet_hours", [9, 23])
    _require(
        type(quiet) is list
        and len(quiet) == 2
        and all(type(h) is int and 0 <= h <= 24 for h in quiet)
    )

    interval = data.get("proactive_interval", 180)
    _require(
        _valid_proactive_interval(interval),
        f"主动插话间隔需为 0（关闭）或 30–{MAX_PROACTIVE_INTERVAL_SECONDS} 秒",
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

    pc = data.get("private_chat", {"enabled": False, "whitelist": []})
    _require(type(pc) is dict and set(pc.keys()) == {"enabled", "whitelist"}, "私聊设置格式有误")
    _require(type(pc["enabled"]) is bool, "私聊开关须为布尔值")
    raw_wl = pc["whitelist"]
    _require(type(raw_wl) is list and len(raw_wl) <= 500, "私聊白名单最多 500 个账号")
    cleaned_private_wl: list[str] = []
    for u in raw_wl:
        _require(isinstance(u, str))
        s = u.strip()
        _require(
            _target_id_valid(s, platform),
            "私聊白名单必须为合法 QQ 号" if platform == "onebot_v11" else "私聊白名单账号格式不正确",
        )
        if s not in cleaned_private_wl:
            cleaned_private_wl.append(s)

    bp = data.get("bot_peers", default_bot_peers_dict())
    _require(
        type(bp) is dict and set(bp.keys()).issubset({"accounts", "hourly_limit", "cooldown_sec"}),
        "机器人防互刷设置格式有误",
    )
    raw_bp_accounts = bp.get("accounts", [])
    _require(type(raw_bp_accounts) is list and len(raw_bp_accounts) <= 100, "标注的机器人账号最多 100 个")
    cleaned_bp_accounts: list[str] = []
    for u in raw_bp_accounts:
        _require(isinstance(u, str))
        s = u.strip()
        _require(
            _target_id_valid(s, platform),
            "机器人账号必须为合法 QQ 号" if platform == "onebot_v11" else "机器人账号格式不正确",
        )
        if s not in cleaned_bp_accounts:
            cleaned_bp_accounts.append(s)
    bp_hourly = bp.get("hourly_limit", 3)
    _require(type(bp_hourly) is int and 0 <= bp_hourly <= 60, "机器人每小时回复上限须为 0–60 的整数")
    bp_cooldown = bp.get("cooldown_sec", 300)
    _require(type(bp_cooldown) is int and 0 <= bp_cooldown <= 3600, "机器人冷却间隔须为 0–3600 秒的整数")

    reply_policy = _validate_reply_policy(data.get("reply_policy"))
    poke_policy = _validate_poke_policy(data.get("poke_policy"))
    group_policies = _validate_group_policies(data.get("group_policies"), platform)

    out = {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "reply_mode": reply_mode,
        "allow_harness_tools": allow_harness_tools,
        "harness_workspace": harness_workspace,
        "live_reply": live_reply,
        "dry_run_in_observe": dry_run_in_observe,
        "enabled_groups": cleaned_groups,
        "private_chat": {"enabled": pc["enabled"], "whitelist": cleaned_private_wl},
        "stickers_enabled": stickers_enabled,
        "stickers": cleaned_stickers,
        "persona": persona.strip(),
        "quiet_hours": list(quiet),
        "proactive_interval": interval,
        "auto_collect": {"enabled": ac["enabled"], "targets": cleaned_targets},
        "bot_peers": {
            "accounts": cleaned_bp_accounts,
            "hourly_limit": bp_hourly,
            "cooldown_sec": bp_cooldown,
        },
        "reply_policy": reply_policy,
        "poke_policy": poke_policy,
        "group_policies": group_policies,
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

    raw_mode = raw_data.get("reply_mode")
    if raw_mode is not None:
        if isinstance(raw_mode, str) and raw_mode in REPLY_MODES:
            base["reply_mode"] = raw_mode
        elif strict:
            raise ValueError(f"Invalid reply_mode: {raw_mode!r}")
    base["allow_harness_tools"] = _strict_bool(
        raw_data.get("allow_harness_tools"),
        default=False,
        strict=strict,
        field_name="allow_harness_tools",
    )
    base["harness_workspace"] = _validate_workspace_path(
        raw_data.get("harness_workspace", ""), strict=strict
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
    base["persona"] = str(raw_data.get("persona") or "").strip()[:PERSONA_MAX_LENGTH]
    qh = raw_data.get("quiet_hours")
    if (
        isinstance(qh, list)
        and len(qh) == 2
        and all(type(h) is int and 0 <= h <= 24 for h in qh)
    ):
        base["quiet_hours"] = list(qh)
    if type(raw_data.get("proactive_interval")) is int:
        iv = raw_data["proactive_interval"]
        base["proactive_interval"] = iv if _valid_proactive_interval(iv) else 180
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
    pc = raw_data.get("private_chat")
    if isinstance(pc, dict):
        dedup_wl: list[str] = []
        for x in pc.get("whitelist") or []:
            s = str(x).strip()
            if _target_id_valid(s, platform) and s not in dedup_wl:
                dedup_wl.append(s)
        base["private_chat"] = {
            "enabled": _strict_bool(
                pc.get("enabled"), default=False, strict=strict, field_name="private_chat.enabled"
            ),
            "whitelist": dedup_wl[:500],
        }
    bp = raw_data.get("bot_peers")
    if isinstance(bp, dict):
        dedup_bp: list[str] = []
        for x in bp.get("accounts") or []:
            s = str(x).strip()
            if _target_id_valid(s, platform) and s not in dedup_bp:
                dedup_bp.append(s)
        hl_raw = bp.get("hourly_limit", 3)
        cd_raw = bp.get("cooldown_sec", 300)
        hl = int(hl_raw) if (type(hl_raw) is int and 0 <= hl_raw <= 60) else 3
        cd = int(cd_raw) if (type(cd_raw) is int and 0 <= cd_raw <= 3600) else 300
        base["bot_peers"] = {"accounts": dedup_bp[:100], "hourly_limit": hl, "cooldown_sec": cd}
    base["reply_policy"] = _normalize_reply_policy(raw_data.get("reply_policy"), strict=strict)
    base["poke_policy"] = _normalize_poke_policy(raw_data.get("poke_policy"), strict=strict)
    base["group_policies"] = _normalize_group_policies(
        raw_data.get("group_policies"), platform=platform, strict=strict
    )
    return base


@dataclass(slots=True)
class BotSettings:
    """Typed runtime snapshot of a character's effective settings for a specific chat."""

    rev: int
    enabled: bool
    live_reply: bool
    dry_run_in_observe: bool
    stickers_enabled: bool
    reply_mode: str = DEFAULT_REPLY_MODE
    allow_harness_tools: bool = False
    harness_workspace: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    persona: str = ""
    persona_memory: str = ""
    quiet_hours: tuple[int, int] = (9, 23)
    proactive_interval: int = 180
    auto_collect_enabled: bool = False
    auto_collect_targets: frozenset[str] = field(default_factory=frozenset)
    private_chat_enabled: bool = False
    private_chat_whitelist: frozenset[str] = field(default_factory=frozenset)
    bot_peer_accounts: frozenset[str] = field(default_factory=frozenset)
    bot_peer_hourly_limit: int = 3
    bot_peer_cooldown_sec: int = 300
    reply_policy: dict[str, Any] = field(default_factory=default_reply_policy_dict)
    poke_policy: dict[str, Any] = field(default_factory=default_poke_policy_dict)
    chat_model_override: dict[str, str] | None = None
    tone: str = "语气自然轻松，短句连发像真人在群里聊天。"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "enabled": self.enabled,
            "live_reply": self.live_reply,
            "dry_run_in_observe": self.dry_run_in_observe,
            "stickers_enabled": self.stickers_enabled,
            "reply_mode": self.reply_mode,
            "allow_harness_tools": self.allow_harness_tools,
            "harness_workspace": self.harness_workspace,
            "labels": dict(self.labels),
            "keys": dict(self.keys),
            "persona": self.persona,
            "persona_memory": self.persona_memory,
            "quiet_hours": self.quiet_hours,
            "proactive_interval": self.proactive_interval,
            "auto_collect_enabled": self.auto_collect_enabled,
            "auto_collect_targets": self.auto_collect_targets,
            "private_chat_enabled": self.private_chat_enabled,
            "private_chat_whitelist": self.private_chat_whitelist,
            "bot_peer_accounts": self.bot_peer_accounts,
            "bot_peer_hourly_limit": self.bot_peer_hourly_limit,
            "bot_peer_cooldown_sec": self.bot_peer_cooldown_sec,
            "reply_policy": dict(self.reply_policy),
            "poke_policy": {
                **self.poke_policy,
                "steps": [dict(s) for s in self.poke_policy.get("steps") or ()],
            },
            "tone": self.tone,
            "chat_model_override": dict(self.chat_model_override) if self.chat_model_override else None,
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
