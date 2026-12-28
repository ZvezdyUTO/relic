"""Per-chat poke counter, step resolution, preset rendering, and bounded FIFO queue items."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

MAX_POKE_QUEUE = 20
MAX_POKE_COUNTERS_PER_ROOM = 512
MAX_RENDERED_PRESET_LENGTH = 400

_PLACEHOLDER_RE = re.compile(r"\{(count|user|bot)\}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


@dataclass(slots=True)
class PokeCounterState:
    count: int = 0
    last_ts: float = 0.0


@dataclass(slots=True)
class PokeQueueItem:
    event_id: str
    chat_type: str
    chat_id: str
    chat_key: str
    chat_name: str
    sender_id: str
    speaker: str
    count: int
    step_index: int
    step: dict[str, Any]
    pinned_mode: str  # "live" | "observe_dry_run"
    queued_at: float
    arrival_seq: int
    stop_seq: int
    trace_id: str
    poke_policy_epoch: int = 0
    poke_live_epoch: int = 0


def poke_scope_key(scope: str, sender_id: str) -> str:
    """Return an isolated counter key distinguishing per-user vs per-room modes."""
    if scope == "per_room":
        return "room"
    return "user:" + str(sender_id or "").strip()


def record_poke_hit(
    counters: dict[str, PokeCounterState],
    key: str,
    *,
    now: float,
    reset_sec: int,
) -> int:
    """Increment the poke counter for key, resetting to 1 after reset_sec of inactivity."""
    prev = counters.get(key)
    if prev is None or (reset_sec > 0 and prev.last_ts > 0 and (now - prev.last_ts) >= reset_sec):
        nxt = 1
    else:
        nxt = prev.count + 1
    counters[key] = PokeCounterState(count=nxt, last_ts=now)

    if len(counters) > MAX_POKE_COUNTERS_PER_ROOM:
        if reset_sec > 0:
            expired = [k for k, v in counters.items() if k != key and (now - v.last_ts) >= reset_sec]
            for k in expired:
                counters.pop(k, None)
        while len(counters) > MAX_POKE_COUNTERS_PER_ROOM:
            oldest_key = min(
                (k for k in counters if k != key),
                key=lambda k: counters[k].last_ts,
                default=None,
            )
            if oldest_key is None:
                break
            counters.pop(oldest_key, None)
    return nxt


def resolve_poke_step(
    steps: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    count: int,
    overflow_mode: str = "clamp",
) -> tuple[int, dict[str, Any] | None]:
    """Select the step dict (0-indexed) matching 1-indexed poke count."""
    if not steps or count <= 0:
        return -1, None
    total = len(steps)
    if count <= total:
        idx = count - 1
    elif overflow_mode == "loop":
        idx = (count - 1) % total
    elif overflow_mode == "silent":
        return -1, None
    else:
        idx = total - 1
    raw = steps[idx]
    return idx, {
        "preset_text": str(raw.get("preset_text") or "").strip(),
        "call_model": bool(raw.get("call_model", False)),
        "poke_back": bool(raw.get("poke_back", False)),
    }


def render_poke_preset(
    template: str,
    *,
    count: int,
    speaker: str,
    bot_name: str,
) -> str:
    """Single-pass placeholder substitution ({count}, {user}, {bot}) without double expansion."""
    values = {
        "count": str(count),
        "user": _CTRL_RE.sub("", str(speaker or "")).strip()[:32] or "群友",
        "bot": _CTRL_RE.sub("", str(bot_name or "")).strip()[:40] or "机器人",
    }
    rendered = _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], str(template or ""))
    return _CTRL_RE.sub("", rendered).strip()[:MAX_RENDERED_PRESET_LENGTH]
