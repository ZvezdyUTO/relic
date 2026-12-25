"""Structured event log and end-to-end decision trace models."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class EventLogEntry:
    kind: str  # "received" | "sent" | "observe" | "silent" | "skip" | "collect" | "platform" | "config" | "error"
    summary: str
    level: str = "info"
    chat_key: str = ""
    chat_name: str = ""
    sender_id: str = ""
    sender_name: str = ""
    message_id: str = ""
    trace_id: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "trace_id": self.trace_id,
            "level": self.level,
            "kind": self.kind,
            "chat_key": self.chat_key,
            "chat_name": self.chat_name,
            "sender_id": self.sender_id,
            "sender_name": self.sender_name,
            "message_id": self.message_id,
            "summary": self.summary,
            "detail": dict(self.detail),
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class DecisionTrace:
    """End-to-end multi-stage trace for every online/dry-run/simulated turn."""

    trace_id: str
    bot_id: str
    platform: str
    chat_key: str
    chat_name: str = ""
    mode: str = "live"  # "live" | "observe_dry_run" | "simulate"
    direct: bool = True
    trigger_mid: str = ""
    trigger_uid: str = ""
    trigger_speaker: str = ""
    trigger_text: str = ""
    quoted_message: list[str] | None = None
    visual_tags: str = ""
    outcome: str = "pending"  # "sent" | "dry_run" | "silent" | "skipped" | "preempted" | "error"
    via: str = ""
    model: str = ""
    planned_bubbles: list[str] = field(default_factory=list)
    final_bubbles: list[str] = field(default_factory=list)
    sticker_id: str = ""
    stages: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "bot_id": self.bot_id,
            "platform": self.platform,
            "chat_key": self.chat_key,
            "chat_name": self.chat_name,
            "mode": self.mode,
            "direct": self.direct,
            "trigger_mid": self.trigger_mid,
            "trigger_uid": self.trigger_uid,
            "trigger_speaker": self.trigger_speaker,
            "trigger_text": self.trigger_text,
            "quoted_message": list(self.quoted_message) if self.quoted_message else None,
            "visual_tags": self.visual_tags,
            "outcome": self.outcome,
            "via": self.via,
            "model": self.model,
            "planned_bubbles": list(self.planned_bubbles),
            "final_bubbles": list(self.final_bubbles),
            "sticker_id": self.sticker_id,
            "stages": dict(self.stages),
            "started_at": self.started_at,
            "elapsed_ms": self.elapsed_ms,
        }
