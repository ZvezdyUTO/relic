"""Core domain entities shared across storage, pipeline, and runtime layers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

OWNER_SPEAKER = "本人"
BOT_SPEAKER = "机器人"
COOLDOWN_SECONDS = 3 * 3600
TEXT_AVOID_SECONDS = 7 * 86400
TEXT_AVOID_RECENT_COUNT = 30
STICKER_AVOID_SECONDS = 2 * 86400
STICKER_AVOID_RECENT_COUNT = 15
STICKER_USAGE_PREFIX = "__sticker__:"
CANDIDATE_RANK_WEIGHTS: tuple[int, ...] = (6, 3, 1)
CARD_FIELDS = ("intents", "emotions", "topics", "synthetic_triggers")


def text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sticker_usage_key(sticker_id: str) -> str:
    return f"{STICKER_USAGE_PREFIX}{sticker_id}"


@dataclass(slots=True)
class ChatRecord:
    """Normalized offline chat log record produced by any registered ChatLogParser."""

    speaker: str
    user_id: str
    text: str
    ts: int
    chat_key: str = ""


@dataclass(slots=True)
class ChatUtterance:
    """A single chat message in active conversation context."""

    mid: str
    speaker: str
    text: str
    ts: int = 0
    uid: str = ""
    proactive: bool = False
    is_backfilled: bool = False

    def as_row(self) -> tuple[str, str, str]:
        return (self.mid, self.speaker, self.text)


@dataclass(slots=True)
class QuotedUtterance:
    """Explicitly quoted parent utterance."""

    speaker: str
    text: str
    mid: str = ""
    uid: str = ""

    def as_pair(self) -> tuple[str, str]:
        return (self.speaker, self.text)


@dataclass(slots=True)
class CorpusBatch:
    id: str
    name: str
    format: str
    target_speaker: str
    pair_count: int
    created_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "format": self.format,
            "target_speaker": self.target_speaker,
            "pair_count": self.pair_count,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class CorpusItem:
    id: int
    trigger: str
    reply: str
    speaker: str = ""
    burst: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    emotions: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    synthetic_triggers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "trigger": self.trigger,
            "reply": self.reply,
            "speaker": self.speaker,
            "burst": list(self.burst),
            "intents": list(self.intents),
            "emotions": list(self.emotions),
            "topics": list(self.topics),
            "synthetic_triggers": list(self.synthetic_triggers),
        }


@dataclass(slots=True)
class PersonaProfile:
    summary: str = ""
    traits: list[str] = field(default_factory=list)
    style: str = ""
    interests: list[str] = field(default_factory=list)
    catchphrases: list[str] = field(default_factory=list)
    sample_count: int = 0
    corpus_total: int = 0
    model: str = ""
    updated_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "traits": list(self.traits),
            "style": self.style,
            "interests": list(self.interests),
            "catchphrases": list(self.catchphrases),
            "sample_count": self.sample_count,
            "corpus_total": self.corpus_total,
            "model": self.model,
            "updated_at": self.updated_at,
        }

    def format_prompt_block(self) -> str:
        if not (self.summary or self.style or self.traits):
            return ""
        parts: list[str] = []
        if self.summary:
            parts.append(self.summary)
        if self.traits:
            parts.append("性格特征：" + "、".join(self.traits))
        if self.style:
            parts.append("说话风格：" + self.style)
        if self.interests:
            parts.append("常聊领域：" + "、".join(self.interests))
        if self.catchphrases:
            parts.append("表达习惯：" + "、".join(self.catchphrases))
        return "\n".join(parts)
