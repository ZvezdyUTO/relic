"""Quota and context errors shared by ACP and HTTP inference."""

from __future__ import annotations

import math
import re
import time
from typing import Callable

from relic.domain.inference import ContextLengthError, InferenceError, QuotaExceededError

MAX_QUOTA_SKIP_SECONDS = 1800.0
DEFAULT_RATE_LIMIT_SKIP_SECONDS = 300.0

_QUOTA_ERR_RE = re.compile(
    r"(?:\b429\b|quota|rate[\s_-]?limit|too many requests|insufficient[_\s]quota|credit|balance|"
    r"额度用完|配额|超出限额|请求过于频繁)",
    re.IGNORECASE,
)
_HARD_QUOTA_RE = re.compile(
    r"(?:insufficient[_\s]quota|quota.{0,20}(?:exceed|exhaust|limit)|额度用完|余额不足)",
    re.IGNORECASE,
)
_CONTEXT_LEN_RE = re.compile(
    r"(?:maximum context length|context_length_exceeded|too many tokens|prompt is too long|"
    r"context window|input length|token limit|exceeds.{0,24}(?:limit|length|tokens))",
    re.IGNORECASE,
)
_WAIT_SECONDS_RE = re.compile(r"(?:retry|reset|after|in|等待)\s*(\d+(?:\.\d+)?)\s*(s|sec|seconds|秒|m|min|minutes|分钟)", re.IGNORECASE)


def is_context_length_error(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    msg = str(exc or "")
    if status in (400, 413, 422) and _CONTEXT_LEN_RE.search(msg):
        return True
    return bool(_CONTEXT_LEN_RE.search(msg))


def detect_quota_exhausted(exc: Exception) -> tuple[bool, float]:
    """Detect quota / rate-limit errors and return (is_quota_error, skip_seconds <= 1800s)."""
    status = getattr(exc, "status_code", None)
    msg = str(exc or "")
    if status != 429 and not _QUOTA_ERR_RE.search(msg):
        return False, 0.0

    # Check HTTP Retry-After header when available
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers and hasattr(headers, "get"):
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                sec = float(str(ra).strip())
                if math.isfinite(sec) and sec > 0:
                    return True, max(30.0, min(MAX_QUOTA_SKIP_SECONDS, sec))
            except ValueError:
                pass

    m = _WAIT_SECONDS_RE.search(msg)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        sec = val * 60.0 if unit in ("m", "min", "minutes", "分钟") else val
        return True, max(30.0, min(MAX_QUOTA_SKIP_SECONDS, sec))

    if _HARD_QUOTA_RE.search(msg):
        return True, MAX_QUOTA_SKIP_SECONDS
    return True, DEFAULT_RATE_LIMIT_SKIP_SECONDS


class QuotaCircuitBreaker:
    """Temporarily skips a quota-exhausted model pool for up to 30 minutes, resetting immediately on credential change."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._tripped: dict[str, tuple[float, str]] = {}
        self._generations: dict[str, int] = {}
        self._config: tuple | None = None

    def sync_config(self, signature: tuple) -> None:
        # Multiple characters observe each new configuration independently.
        if self._config is not None and signature != self._config:
            self.reset()
        self._config = signature

    def generation(self, pool: str) -> int:
        return self._generations.setdefault(pool, 0)

    def is_open(self, pool: str) -> tuple[bool, float, str]:
        entry = self._tripped.get(pool)
        if not entry:
            return False, 0.0, ""
        until, reason = entry
        rem = until - self._clock()
        if rem <= 0:
            self._tripped.pop(pool, None)
            return False, 0.0, ""
        return True, round(rem, 1), reason

    def trip(
        self,
        pool: str,
        seconds: float,
        reason: str = "quota_exhausted",
        *,
        expected_gen: int | None = None,
    ) -> None:
        if expected_gen is not None and self.generation(pool) != expected_gen:
            return
        dur = max(1.0, min(MAX_QUOTA_SKIP_SECONDS, float(seconds)))
        self._tripped[pool] = (self._clock() + dur, reason)

    def reset(self, pool: str | None = None) -> None:
        if pool is None:
            for k in self._generations.keys() | self._tripped.keys():
                self._generations[k] = self._generations.get(k, 0) + 1
            self._tripped.clear()
        else:
            self._generations[pool] = self._generations.get(pool, 0) + 1
            self._tripped.pop(pool, None)


def classify_error(exc: Exception) -> InferenceError:
    if isinstance(exc, InferenceError):
        return exc
    if is_context_length_error(exc):
        return ContextLengthError("context_length_exceeded")
    exhausted, delay = detect_quota_exhausted(exc)
    if exhausted:
        return QuotaExceededError(skip_seconds=delay)
    return InferenceError(str(exc))
