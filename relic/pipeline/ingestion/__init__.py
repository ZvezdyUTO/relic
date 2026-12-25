"""Offline ingestion, semantic card enrichment, and persona memory distillation package."""

from relic.pipeline.ingestion.enrichment import enrich_corpus, generate_card, vector_model_key
from relic.pipeline.ingestion.extractors import (
    extract_pairs,
    extract_pairs_with_stats,
    extract_quote_candidates,
    extract_solo_entries,
    extract_solo_entries_with_stats,
    is_solo_speaker_records,
)
from relic.pipeline.ingestion.parsers import (
    DEFAULT_PARSER_REGISTRY,
    ParserRegistry,
    diagnose_parse_failure,
    parse_chat_log,
    register_chat_parser,
)
from relic.pipeline.ingestion.persona_builder import build_persona_memory
from relic.pipeline.ingestion.text_utils import (
    clean_text,
    is_usable_message,
    retrieve_corpus_bm25,
    sanitize_quote_text,
    segments_to_text,
    strip_leading_bot_mention,
    tokenize_terms,
)

__all__ = [
    "DEFAULT_PARSER_REGISTRY",
    "ParserRegistry",
    "build_persona_memory",
    "clean_text",
    "diagnose_parse_failure",
    "enrich_corpus",
    "extract_pairs",
    "extract_pairs_with_stats",
    "extract_quote_candidates",
    "extract_solo_entries",
    "extract_solo_entries_with_stats",
    "generate_card",
    "is_solo_speaker_records",
    "is_usable_message",
    "parse_chat_log",
    "register_chat_parser",
    "retrieve_corpus_bm25",
    "sanitize_quote_text",
    "segments_to_text",
    "strip_leading_bot_mention",
    "tokenize_terms",
    "vector_model_key",
]
