"""Typed stage inputs and outputs across the pluggable retrieval & decision pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class TurnContext:
    """Strictly immutable turn context passed across Planner, Retrieval, Selector, and Critic."""

    bot_id: str
    bot_name: str
    chat_key: str
    rows: Sequence[tuple[str, str, str]]
    direct: bool
    private: bool = False
    quoted_message: tuple[str, str] | None = None
    visual_tags: str | None = None
    timing: tuple[Mapping[str, int], int | None] | None = None
    persona_memory: str = ""
    tone: str = "语气自然轻松，短句连发像真人在群里聊天。"
    labels: Mapping[str, str] = field(default_factory=dict)
    cooling: frozenset[str] | set[str] = field(default_factory=frozenset)
    options: frozenset[str] | set[str] = field(default_factory=lambda: frozenset({"reply"}))
    enable_critic: bool = True
    has_corpus: bool = True
    min_bubbles: int = 2
    max_bubbles: int = 5

    def __post_init__(self) -> None:
        lo = max(1, min(8, int(self.min_bubbles)))
        hi = max(lo, min(8, int(self.max_bubbles)))
        object.__setattr__(self, "min_bubbles", lo)
        object.__setattr__(self, "max_bubbles", hi)
        object.__setattr__(
            self,
            "rows",
            tuple((str(m), str(s), str(t)) for m, s, t in (self.rows or ())),
        )
        if self.quoted_message is not None:
            object.__setattr__(
                self,
                "quoted_message",
                (str(self.quoted_message[0]), str(self.quoted_message[1])),
            )
        if self.timing is not None:
            ages, gap = self.timing
            object.__setattr__(self, "timing", (MappingProxyType(dict(ages)), gap))
        object.__setattr__(self, "labels", MappingProxyType(dict(self.labels or {})))
        object.__setattr__(self, "cooling", frozenset(self.cooling or ()))
        object.__setattr__(self, "options", frozenset(self.options or ()))


@dataclass(slots=True)
class RetrievalPlan:
    """Output of Stage 1 (HyDE Retrieval Planning)."""

    queries: list[str] = field(default_factory=list)
    mood: str = ""
    reply_intent: str = ""
    response_act: list[str] = field(default_factory=list)
    used_model: bool = False
    model: str = ""
    elapsed_ms: int = 0
    error: str = ""

    def to_meta_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"queries": list(self.queries), "mood": self.mood}
        if self.reply_intent:
            out["reply_intent"] = self.reply_intent
        if self.response_act:
            out["response_act"] = list(self.response_act)
        return out


@dataclass(slots=True)
class RecallReport:
    """Output of Stage 2 (Multi-route Hybrid Recall + Cooldown + Stratified MMR)."""

    candidates: list[dict[str, Any]] = field(default_factory=list)
    routes: dict[str, int] = field(
        default_factory=lambda: {
            "hyde": 0,
            "act": 0,
            "vector": 0,
            "raw": 0,
            "exploration": 0,
            "lexical": 0,
        }
    )
    route_latencies_ms: dict[str, int] = field(default_factory=dict)
    route_count: int = 0
    recalled: int = 0
    cooldown_filtered: int = 0
    fresh_count: int = 0
    candidate_count: int = 0
    context_count: int = 0
    cooling_hashes: set[str] = field(default_factory=set)
    vector_error: str = ""
    route_errors: dict[str, str] = field(default_factory=dict)
    reranker_errors: dict[str, str] = field(default_factory=dict)
    elapsed_ms: int = 0

    def to_legacy_meta(self, plan: RetrievalPlan) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "queries": list(plan.queries),
            "mood": plan.mood,
            "routes": dict(self.routes),
            "context_count": self.context_count,
            "candidate_count": self.candidate_count,
            "route_count": self.route_count,
            "recalled": self.recalled,
            "cooldown_filtered": self.cooldown_filtered,
            "fresh_count": self.fresh_count,
        }
        if plan.reply_intent:
            meta["reply_intent"] = plan.reply_intent
        if plan.response_act:
            meta["response_act"] = list(plan.response_act)
        if self.vector_error:
            meta["vector_error"] = self.vector_error
        return meta


@dataclass(slots=True)
class DraftDecision:
    """Output of Stage 3A (Function Calling or Local Heuristic Selection)."""

    action: str  # "reply" | "sticker" | "silent"
    bubbles: list[str] = field(default_factory=list)
    selected_ids: list[str] = field(default_factory=list)
    sticker_id: str = ""
    source: str = ""
    via: str = "local"  # "model" | "local" | "unavailable"
    tool_name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    elapsed_ms: int = 0
    error: str = ""
    error_detail: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class CriticReport:
    """Output of Stage 3B (Deletion-Only Critic)."""

    enabled: bool = True
    verdict: str = "skipped"  # "keep" | "revise" | "reject" | "skipped" | "error"
    input_ids: list[str] = field(default_factory=list)
    kept_ids: list[str] = field(default_factory=list)
    input_bubbles: list[str] = field(default_factory=list)
    final_bubbles: list[str] = field(default_factory=list)
    dropped_bubbles: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    error: str = ""


@dataclass(slots=True)
class TurnOutcome:
    """Unified decision output returned by DecisionCoordinator."""

    action: dict[str, Any]
    plan: RetrievalPlan
    recall: RecallReport
    draft: DraftDecision
    critic: CriticReport
    trace_id: str = ""
    elapsed_ms: int = 0
