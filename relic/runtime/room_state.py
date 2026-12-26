"""Per-room arrival-order state machine and rate-window quota."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

WINDOW_SECONDS = 300
MAX_PER_KIND = 8


@dataclass
class RoomState:
    """Tracks monotonic arrival, direct, stop, and proactive generation counters for a single chat."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    arrival_seq: int = 0
    latest_direct_arrival: int = 0
    latest_stop_arrival: int = 0
    generation: int = 0
    handled_generation: int = -1
    stop_seq: int = 0
    direct_seq: int = 0
    active_direct: int = 0
    active_trace_id: str = ""
    last_direct_ts: float = 0.0
    proactive_cancellable: set[asyncio.Task[None]] = field(default_factory=set)
    through: str | None = None
    quote: tuple[str, tuple[str, str, str]] | None = None
    mute_until: float = 0.0
    last_sent: float = 0.0
    last_rate_notice_ts: float = 0.0
    proactive_sent: list[float] = field(default_factory=list)

    def clear_proactive(self) -> None:
        self.through = None
        self.quote = None

    def cancel_proactive(self) -> None:
        """Cancel all cancellable proactive tasks (sleep/retrieval/LLM), never mid-send bookkeeping."""
        self.generation += 1
        self.clear_proactive()
        for t in list(self.proactive_cancellable):
            if not t.done():
                t.cancel()
        self.proactive_cancellable.clear()

    def has_space(self, now: float, count: int = 1) -> bool:
        self.proactive_sent[:] = [t for t in self.proactive_sent if t > now - WINDOW_SECONDS]
        return len(self.proactive_sent) + count <= MAX_PER_KIND
