"""Providers layer: OpenAI-compatible LLM/Vision/Embedding gateway and safe image/sticker processing."""

from relic.providers.media import (
    IMAGE_ASK,
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    TAGS,
    VISION_PROMPT,
    VisionRecognizer,
    parse_vision_labels,
    poster,
    save_sticker_bytes,
    sticker_request,
    sticker_text,
    validate_and_ext,
)
from relic.providers.openai_compat import (
    OpenAICompatGateway,
    embed_text,
    fetch_openai_models,
    isolated_openai_env,
    make_openai_client,
    test_api_connection,
    unit_vector,
)

__all__ = [
    "IMAGE_ASK",
    "MAX_IMAGE_BYTES",
    "MAX_IMAGE_PIXELS",
    "OpenAICompatGateway",
    "TAGS",
    "VISION_PROMPT",
    "VisionRecognizer",
    "embed_text",
    "fetch_openai_models",
    "isolated_openai_env",
    "make_openai_client",
    "parse_vision_labels",
    "poster",
    "save_sticker_bytes",
    "sticker_request",
    "sticker_text",
    "test_api_connection",
    "unit_vector",
    "validate_and_ext",
]
