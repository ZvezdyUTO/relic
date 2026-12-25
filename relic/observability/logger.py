"""Structured logging with per-task context variables (bot_id, chat_key, trace_id)."""

from __future__ import annotations

import contextvars
import logging
import sys
from contextlib import contextmanager
from typing import Iterator

_BOT_ID: contextvars.ContextVar[str] = contextvars.ContextVar("relic_bot_id", default="-")
_CHAT_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("relic_chat_key", default="-")
_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar("relic_trace_id", default="-")
_CONFIGURED = False


class _ContextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        bot = getattr(record, "bot_id", None) or _BOT_ID.get()
        chat = getattr(record, "chat_key", None) or _CHAT_KEY.get()
        trace = getattr(record, "trace_id", None) or _TRACE_ID.get()
        prefix_parts = [p for p in (bot if bot != "-" else "", chat if chat != "-" else "", trace if trace != "-" else "") if p]
        ctx_tag = f"[{' | '.join(prefix_parts)}] " if prefix_parts else ""
        ts = self.formatTime(record, "%Y-%m-%d %H:%M:%S")
        msg = record.getMessage()
        base = f"{ts} {record.levelname:<5} {ctx_tag}{msg}"
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def configure_logging(level: int = logging.INFO) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    root = logging.getLogger("relic")
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_ContextFormatter())
        root.addHandler(handler)
    root.propagate = False
    _CONFIGURED = True


def get_logger(name: str = "relic") -> logging.Logger:
    configure_logging()
    full_name = name if name.startswith("relic") else f"relic.{name}"
    return logging.getLogger(full_name)


@contextmanager
def bind_log_context(
    *,
    bot_id: str | None = None,
    chat_key: str | None = None,
    trace_id: str | None = None,
) -> Iterator[None]:
    tokens: list[tuple[contextvars.ContextVar[str], contextvars.Token[str]]] = []
    if bot_id is not None:
        tokens.append((_BOT_ID, _BOT_ID.set(bot_id)))
    if chat_key is not None:
        tokens.append((_CHAT_KEY, _CHAT_KEY.set(chat_key)))
    if trace_id is not None:
        tokens.append((_TRACE_ID, _TRACE_ID.set(trace_id)))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)
