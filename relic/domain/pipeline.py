"""Typed stage inputs and outputs across the pluggable retrieval & decision pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class CandidateItem:
    """Single verified outbound unit inside a ranked reply candidate."""

    kind: str  # "text" | "sticker"
    text: str = ""
    sticker_id: str = ""
    short_id: str = ""
    recovery: str = ""  # "id_match" | "text_recovery" | "label_recovery"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.kind}
        if self.kind == "sticker":
            out["id"] = self.sticker_id
        else:
            out["text"] = self.text
        if self.short_id:
            out["short_id"] = self.short_id
        if self.recovery:
            out["recovery"] = self.recovery
        return out


@dataclass(slots=True)
class VerifiedCandidate:
    """A single model-proposed candidate after dual ID+text verification against the canonical corpus."""

    rank: int
    weight: int
    items: list[CandidateItem] = field(default_factory=list)
    truncated: bool = False
    dropped_lines: list[str] = field(default_factory=list)
    status: str = "valid"  # "valid" | "filtered" | "prefix_rescued" | "chosen"

    def text_bubbles(self) -> list[str]:
        return [it.text for it in self.items if it.kind == "text" and it.text]

    def sticker_ids(self) -> list[str]:
        return [it.sticker_id for it in self.items if it.kind == "sticker" and it.sticker_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "weight": self.weight,
            "status": self.status,
            "truncated": self.truncated,
            "items": [it.to_dict() for it in self.items],
            "dropped_lines": list(self.dropped_lines),
        }


@dataclass(slots=True)
class CatalogSummary:
    """Telemetry summary for full-corpus prompt packing and per-chat avoidance preparation."""

    total_rows: int = 0
    unique_count: int = 0
    included_count: int = 0
    total_chars: int = 0
    est_tokens: int = 0
    digest: str = ""
    truncated_to_budget: bool = False
    avoid_count: int = 0
    avoid_sticker_count: int = 0
    sticker_count: int = 0
    elapsed_ms: int = 0
    mode: str = "corpus"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "total_rows": self.total_rows,
            "unique_count": self.unique_count,
            "included_count": self.included_count,
            "total_chars": self.total_chars,
            "est_tokens": self.est_tokens,
            "digest": self.digest,
            "truncated_to_budget": self.truncated_to_budget,
            "avoid_count": self.avoid_count,
            "avoid_sticker_count": self.avoid_sticker_count,
            "sticker_count": self.sticker_count,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.mode and self.mode != "corpus":
            out["mode"] = self.mode
        return out


@dataclass(frozen=True, slots=True)
class TurnContext:
    """Strictly immutable turn context passed across decision stages."""

    bot_id: str
    bot_name: str
    chat_key: str
    rows: Sequence[tuple[str, str, str]]
    direct: bool
    private: bool = False
    quoted_message: tuple[str, str] | None = None
    quoted_context: Sequence[tuple[str, str, str]] = ()
    visual_tags: str | None = None
    inline_image_names: Sequence[str] = ()
    timing: tuple[Mapping[str, int], int | None] | None = None
    persona_memory: str = ""
    persona: str = ""
    tone: str = "语气自然轻松，短句连发像真人在群里聊天。"
    labels: Mapping[str, str] = field(default_factory=dict)
    cooling: frozenset[str] | set[str] = field(default_factory=frozenset)
    avoid_lines: Sequence[str] = ()
    avoid_text_hashes: frozenset[str] | set[str] = field(default_factory=frozenset)
    avoid_sticker_ids: frozenset[str] | set[str] = field(default_factory=frozenset)
    opponent_text_hashes: frozenset[str] | set[str] = field(default_factory=frozenset)
    options: frozenset[str] | set[str] = field(default_factory=lambda: frozenset({"reply"}))
    enable_critic: bool = False
    has_corpus: bool = True
    min_bubbles: int = 2
    max_bubbles: int = 5
    chat_model_override: Mapping[str, str] | None = None
    reply_mode: str = "corpus"
    allow_tools: bool = False
    workspace_dir: str = ""
    dry_run: bool = False
    sandbox: bool = False
    expected_tool_epoch: int | None = None
    tool_auth_check: Any = None

    def __post_init__(self) -> None:
        eff_mode = "ai" if self.reply_mode == "ai" else "corpus"
        eff_dry_run = bool(self.dry_run)
        eff_sandbox = bool(self.sandbox)
        eff_tools = bool(self.allow_tools and eff_mode == "ai" and not eff_dry_run)
        eff_ws = str(self.workspace_dir or "").strip() if eff_tools else ""
        object.__setattr__(self, "reply_mode", eff_mode)
        object.__setattr__(self, "dry_run", eff_dry_run)
        object.__setattr__(self, "sandbox", eff_sandbox)
        object.__setattr__(self, "allow_tools", eff_tools)
        object.__setattr__(self, "workspace_dir", eff_ws)
        if self.chat_model_override:
            object.__setattr__(self, "chat_model_override", MappingProxyType(dict(self.chat_model_override)))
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
        object.__setattr__(
            self,
            "quoted_context",
            tuple((str(m), str(s), str(t)) for m, s, t in (self.quoted_context or ())),
        )
        object.__setattr__(
            self,
            "inline_image_names",
            tuple(str(n) for n in (self.inline_image_names or ()) if str(n).strip()),
        )
        if self.timing is not None:
            ages, gap = self.timing
            object.__setattr__(self, "timing", (MappingProxyType(dict(ages)), gap))
        object.__setattr__(self, "labels", MappingProxyType(dict(self.labels or {})))
        object.__setattr__(self, "cooling", frozenset(self.cooling or ()))
        object.__setattr__(
            self,
            "avoid_lines",
            tuple(str(x) for x in (self.avoid_lines or ()) if str(x).strip()),
        )
        merged_text_avoid = frozenset(self.avoid_text_hashes or ()) | frozenset(self.cooling or ())
        object.__setattr__(self, "avoid_text_hashes", merged_text_avoid)
        object.__setattr__(self, "avoid_sticker_ids", frozenset(self.avoid_sticker_ids or ()))
        object.__setattr__(
            self, "opponent_text_hashes", frozenset(self.opponent_text_hashes or ())
        )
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
    """Output of full-corpus candidate selection, dual verification, avoidance filtering, and weighted draw."""

    action: str  # "reply" | "sticker" | "silent"
    bubbles: list[str] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    selected_ids: list[str] = field(default_factory=list)
    sticker_id: str = ""
    source: str = ""
    via: str = "local"  # "model" | "local" | "unavailable"
    tier: str = ""  # "primary" | "fast" | "backup" | "relay" | "local_match" | "random_original" | "silent"
    tool_name: str = ""
    chosen_rank: int = 0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    verification: dict[str, Any] = field(default_factory=dict)
    avoidance: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    elapsed_ms: int = 0
    error: str = ""
    error_detail: dict[str, Any] = field(default_factory=dict)
    _trusted_ai_token: Any = field(default=None, repr=False, compare=False)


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
