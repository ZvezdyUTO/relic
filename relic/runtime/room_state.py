"""Per-room arrival-order state machine and rate-window quota."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from relic.runtime.poke import PokeCounterState, PokeQueueItem

WINDOW_SECONDS = 300
MAX_PER_KIND = 8

BatchItem = tuple[str, str, str]
Quote = tuple[str, BatchItem] | None


class ProactiveBatch(NamedTuple):
    items: list[BatchItem]
    count: int
    start_ts: float
    target: str | None
    quote: Quote


@dataclass
class RoomState:
    """Tracks monotonic arrival, direct, stop, and proactive generation counters for a single chat."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    arrival_seq: int = 0
    latest_direct_arrival: int = 0
    latest_stop_arrival: int = 0
    generation: int = 0
    stop_seq: int = 0
    direct_seq: int = 0
    active_direct: int = 0
    active_trace_id: str = ""
    direct_idle: asyncio.Event = field(default_factory=asyncio.Event)
    proactive_watermark_ts: float = 0.0
    proactive_batch_start_ts: float = 0.0
    proactive_batch_count: int = 0
    proactive_batch_items: list[BatchItem] = field(default_factory=list)
    proactive_deadline: float = 0.0
    proactive_timer_task: asyncio.Task[Any] | None = None
    proactive_pending_seq: int | None = None
    proactive_pinned_mode: str = "live"
    proactive_trace_id: str = ""
    proactive_interval: int = 0
    proactive_chat_id: str = ""
    proactive_chat_name: str = ""
    proactive_cancellable: set[asyncio.Task[None]] = field(default_factory=set)
    through: str | None = None
    quote: Quote = None
    mute_until: float = 0.0
    last_sent: float = 0.0
    last_rate_notice_ts: float = 0.0
    proactive_sent: list[float] = field(default_factory=list)
    poke_counters: dict[str, PokeCounterState] = field(default_factory=dict)
    poke_queue: deque[PokeQueueItem] = field(default_factory=deque)
    poke_worker_task: asyncio.Task[Any] | None = None
    poke_policy_epoch: int = 0
    poke_live_epoch: int = 0

    def clear_poke_queue(self, *, up_to_arrival: int | None = None) -> None:
        if up_to_arrival is None:
            self.poke_queue.clear()
        else:
            self.poke_queue = deque(
                it for it in self.poke_queue if it.arrival_seq > up_to_arrival
            )

    def append_proactive_batch(
        self, mid: str, speaker: str, text: str, quote: Quote, now: float, pinned_mode: str
    ) -> None:
        if not self.proactive_batch_count:
            self.proactive_batch_start_ts = now
            self.proactive_pinned_mode = pinned_mode
        elif pinned_mode == "observe_dry_run":
            # A later configuration change must never promote a queued trial to a live turn.
            self.proactive_pinned_mode = pinned_mode
        self.through, self.quote = mid, quote
        self.proactive_batch_count += 1
        self.proactive_batch_items.append((mid, speaker, text))
        del self.proactive_batch_items[:-50]

    def take_proactive_batch(self) -> ProactiveBatch:
        batch = ProactiveBatch(
            self.proactive_batch_items, self.proactive_batch_count, self.proactive_batch_start_ts,
            self.through, self.quote,
        )
        self.clear_proactive_batch()
        return batch

    def clear_proactive_batch(self) -> None:
        timer = self.proactive_timer_task
        if timer is not None and not timer.done() and timer is not asyncio.current_task():
            timer.cancel()
        self.proactive_timer_task = None
        self.proactive_pending_seq = None
        self.proactive_deadline = 0.0
        self.proactive_batch_start_ts = 0.0
        self.proactive_batch_count = 0
        self.proactive_batch_items = []
        self.proactive_trace_id = ""
        self.proactive_interval = 0
        self.proactive_pinned_mode = "live"
        self.through = None
        self.quote = None

    def cancel_running_proactive(self) -> None:
        for task in self.proactive_cancellable:
            if not task.done():
                task.cancel()
        self.proactive_cancellable.clear()

    def cancel_proactive(self, *, pending_only: bool = False) -> None:
        """Cancel the timer and, unless pending_only, interruptible work from earlier batches."""
        self.generation += 1
        self.clear_proactive_batch()
        if not pending_only:
            self.cancel_running_proactive()

    def has_space_at(self, at: float, count: int = 1) -> bool:
        """Forecast capacity without expiring entries still needed by an in-flight turn."""
        return sum(1 for t in self.proactive_sent if t > at - WINDOW_SECONDS) + count <= MAX_PER_KIND

    def has_space(self, now: float, count: int = 1) -> bool:
        self.proactive_sent[:] = [t for t in self.proactive_sent if t > now - WINDOW_SECONDS]
        return len(self.proactive_sent) + count <= MAX_PER_KIND
