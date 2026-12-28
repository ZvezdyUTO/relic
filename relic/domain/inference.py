"""Backend-independent inference requests, rendering and failure modes."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ImageAttachment:
    mime_type: str
    data: bytes
    name: str = ""


@dataclass(frozen=True, slots=True)
class InferenceRequest:
    system_instruction: str
    corpus_block: str = ""
    system_digest: str = ""
    turn_instruction: str = ""
    avoid_lines: tuple[str, ...] = ()
    conversation_block: str = ""
    images: tuple[ImageAttachment, ...] = ()
    session_key: str = ""
    session_store_path: str = ""
    bot_id: str = ""
    bot_name: str = ""
    chat_key: str = ""
    max_tokens: int = 2048
    timeout: float = 120.0
    allow_tools: bool = False
    workspace_dir: str = ""
    image_cue: str = ""
    expose_session_key: bool = False


def compute_system_digest(system_instruction: str, corpus_block: str) -> str:
    return hashlib.sha256(f"{system_instruction}\0{corpus_block}".encode()).hexdigest()


def render_system_text(req: InferenceRequest) -> str:
    return "\n\n".join(filter(None, (req.system_instruction, req.corpus_block)))


def render_user_text(
    req: InferenceRequest, *, avoid_lines: Sequence[str] | None = None, followup: bool = False,
) -> str:
    sections = [req.turn_instruction]
    lines = req.avoid_lines if avoid_lines is None else avoid_lines
    if lines:
        heading = "【新增要避开的话（请勿选用）】" if followup else "【本次要避开的话（请勿选用）】"
        sections.append(heading + "\n" + "\n".join(lines))
    if req.conversation_block:
        cue = (
            req.image_cue or " 【附带了本轮图片，请结合画面内容挑原话接话】"
            if req.images
            else ""
        )
        sections.append("【当前对话】\n" + req.conversation_block + cue)
    return "\n\n".join(filter(None, sections))


def render_full_prompt_text(req: InferenceRequest) -> str:
    return "\n\n".join(filter(None, (render_system_text(req), render_user_text(req))))


@dataclass(frozen=True, slots=True)
class InferenceResponse:
    text: str
    model: str = ""
    effort: str = ""
    backend: str = ""
    session_id: str = ""


@dataclass(frozen=True, slots=True)
class RouteTarget:
    tier: str
    backend: str
    kind: str
    model: str
    effort: str = ""
    pool: str = ""
    pool_gen: int = 0
    timeout: float = 120.0
    fast_mode: bool = False
    supports_image: bool = False


class InferenceError(RuntimeError):
    pass


class QuotaExceededError(InferenceError):
    def __init__(self, reason: str = "quota_exhausted", skip_seconds: float = 300.0, status_code: int = 429) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason
        self.skip_seconds = skip_seconds


class ContextLengthError(InferenceError):
    pass


class ToolCallRejectedError(InferenceError):
    pass


class BackendTimeoutError(InferenceError):
    pass
