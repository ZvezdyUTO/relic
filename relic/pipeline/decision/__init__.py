"""Online decision pipeline package (派经 full-corpus select-only architecture)."""

from relic.pipeline.decision.catalog import (
    CorpusCatalog,
    StickerCatalog,
    build_catalog_from_hits,
    build_corpus_catalog,
    build_sticker_catalog,
    fit_catalog_to_budget,
    normalize_for_match,
)
from relic.pipeline.decision.coordinator import (
    CharacterEngine,
    DecisionCoordinator,
    DEFAULT_DECISION_COORDINATOR,
    Engine,
    PreparedTurn,
)
from relic.pipeline.decision.direct_ai import (
    DirectAISelector,
    ParsedAIReply,
    build_ai_inference_request,
    parse_ai_reply,
)
from relic.pipeline.decision.formatting import (
    CRITIC_CONTEXT_LIMIT,
    PLAN_CONTEXT_LIMIT,
    clip_head_tail,
    extract_json_object,
    format_age,
    format_messages,
)
from relic.pipeline.decision.prompting import (
    MAX_AVOID_PROMPT_LINES,
    build_full_corpus_messages,
    build_inference_request,
    build_system_prompt,
    build_user_prompt,
    format_conversation_block,
)
from relic.pipeline.decision.sampler import DrawResult, filter_and_draw_candidate
from relic.pipeline.decision.selector import (
    SILENT_ACTION,
    FullCorpusSelector,
    local_fallback_select,
    make_reply_action,
)
from relic.pipeline.decision.verifier import (
    VerificationResult,
    parse_and_verify_candidates,
    texts_roughly_match,
)

__all__ = [
    "CRITIC_CONTEXT_LIMIT",
    "CharacterEngine",
    "CorpusCatalog",
    "DEFAULT_DECISION_COORDINATOR",
    "DecisionCoordinator",
    "DirectAISelector",
    "DrawResult",
    "Engine",
    "FullCorpusSelector",
    "MAX_AVOID_PROMPT_LINES",
    "PLAN_CONTEXT_LIMIT",
    "ParsedAIReply",
    "PreparedTurn",
    "SILENT_ACTION",
    "StickerCatalog",
    "VerificationResult",
    "build_ai_inference_request",
    "build_catalog_from_hits",
    "build_corpus_catalog",
    "build_full_corpus_messages",
    "build_inference_request",
    "build_sticker_catalog",
    "build_system_prompt",
    "build_user_prompt",
    "clip_head_tail",
    "extract_json_object",
    "filter_and_draw_candidate",
    "fit_catalog_to_budget",
    "format_age",
    "format_conversation_block",
    "format_messages",
    "local_fallback_select",
    "make_reply_action",
    "normalize_for_match",
    "parse_ai_reply",
    "parse_and_verify_candidates",
    "texts_roughly_match",
]
