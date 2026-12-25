"""Pluggable hybrid retrieval package."""

from relic.pipeline.retrieval.diversifier import diversify_candidates
from relic.pipeline.retrieval.fusion import rrf_fuse
from relic.pipeline.retrieval.quality import (
    ACT_PATTERNS,
    CANDIDATE_LIMIT,
    RRF_K,
    detect_response_acts,
    is_solo_echo,
    local_quality_multiplier,
    sample_local,
)
from relic.pipeline.retrieval.routes import (
    ActBucketRoute,
    ExplorationRoute,
    HydeLexicalRoute,
    RawQuoteRoute,
    RecallQueryContext,
    RecallRouteRegistry,
    SemanticVectorRoute,
    build_default_route_registry,
)
from relic.pipeline.retrieval.service import (
    DEFAULT_RETRIEVAL_PIPELINE,
    RetrievalPipeline,
    hybrid_recall,
)

__all__ = [
    "ACT_PATTERNS",
    "ActBucketRoute",
    "CANDIDATE_LIMIT",
    "DEFAULT_RETRIEVAL_PIPELINE",
    "ExplorationRoute",
    "HydeLexicalRoute",
    "RRF_K",
    "RawQuoteRoute",
    "RecallQueryContext",
    "RecallRouteRegistry",
    "RetrievalPipeline",
    "SemanticVectorRoute",
    "build_default_route_registry",
    "detect_response_acts",
    "diversify_candidates",
    "hybrid_recall",
    "is_solo_echo",
    "local_quality_multiplier",
    "rrf_fuse",
    "sample_local",
]
