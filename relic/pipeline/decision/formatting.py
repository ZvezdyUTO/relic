"""Structured prompt context clipping, age tagging, and JSON extraction helpers."""

from __future__ import annotations

import json
import re
from typing import Any

PLAN_CONTEXT_LIMIT = 16
CRITIC_CONTEXT_LIMIT = 8


def clip_head_tail(text: str | None, max_len: int = 300) -> str:
    """Preserve both opening and closing clauses when truncating long messages or quotes."""
    s = (text or "").strip()
    if len(s) <= max_len:
        return s
    head = int(max_len * 0.62)
    tail = max_len - head - 5
    return f"{s[:head]} ... {s[-tail:]}" if tail > 0 else s[:max_len]


def format_age(seconds: int | float | None) -> str:
    if seconds is None or seconds < 120:
        return ""
    mins = int(seconds // 60)
    if mins < 60:
        return f"{mins}分钟前"
    hours = mins // 60
    if hours < 24:
        return f"{hours}小时前"
    return f"{hours // 24}天前"


def format_messages(
    rows: list[tuple[str, str, str]],
    ages: dict[str, int] | None = None,
    *,
    max_len: int = 300,
) -> list[list[str]]:
    out: list[list[str]] = []
    age_map = ages or {}
    for mid, speaker, text in rows:
        tag = format_age(age_map.get(mid))
        body = clip_head_tail(text, max_len=max_len)
        out.append([speaker, f"[{tag}] {body}" if tag else body])
    return out


def extract_json_object(raw: Any) -> dict[str, Any] | None:
    """Extract the first JSON object from model output, tolerating markdown code fences."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    escaped = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start : idx + 1])
                        return obj if isinstance(obj, dict) else None
                    except ValueError:
                        return None
    return None
