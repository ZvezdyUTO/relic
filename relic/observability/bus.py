"""Per-bot live pub/sub bus and active stage tracker for Server-Sent Events (SSE)."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any


class BotLiveBus:
    """Tracks in-flight turn stages, pending rooms, and fans out live events to SSE subscribers."""

    def __init__(self, bot_id: str) -> None:
        self.bot_id = bot_id
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        self._pending_seq = 0
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._active_stages: dict[str, dict[str, Any]] = {}
        self._pending_rooms: dict[str, dict[str, Any]] = {}

    @property
    def closed(self) -> bool:
        return self._closed

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is not None:
            self._loop = loop
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any] | None]:
        self.bind_loop()
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=128)
        with self._lock:
            if self._closed:
                q.put_nowait(None)
                return q
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def set_pending_room(
        self,
        chat_key: str,
        *,
        chat_name: str = "",
        direct: bool = False,
        trigger_at: float | None = None,
        preview: str = "",
        pending_count: int = 1,
        interval_sec: int = 0,
    ) -> int:
        with self._lock:
            if self._closed:
                return self._pending_seq
            self._pending_seq += 1
            seq = self._pending_seq
            self._pending_rooms[chat_key] = {
                "seq": seq,
                "chat_key": chat_key,
                "chat_name": chat_name or chat_key,
                "direct": direct,
                "trigger_at": time.time() if trigger_at is None else trigger_at,
                "pending_count": pending_count,
                "interval_sec": interval_sec,
                "preview": preview[:80],
            }
        self.emit("pending", {"pending_rooms": self.runtime_state()["pending_rooms"]})
        return seq

    def clear_pending_room(self, chat_key: str, seq: int | None = None) -> None:
        with self._lock:
            cur = self._pending_rooms.get(chat_key)
            if cur is None or (seq is not None and cur["seq"] != seq):
                return
            del self._pending_rooms[chat_key]
        self.emit("pending", {"pending_rooms": self.runtime_state()["pending_rooms"]})

    def set_stage(
        self,
        trace_id: str,
        *,
        chat_key: str,
        chat_name: str = "",
        stage: str,
        model: str = "",
        trigger_text: str = "",
        trigger_speaker: str = "",
        trigger_uid: str = "",
        trigger_mid: str = "",
        detail: str = "",
        started_at: float | None = None,
        progress: list[dict[str, Any]] | None = None,
        catalog_count: int | None = None,
        batch: dict[str, Any] | None = None,
        reply_mode: str = "",
    ) -> None:
        now = time.time()
        with self._lock:
            if self._closed:
                return
            prev = self._active_stages.get(trace_id)
            started = started_at if started_at is not None else (prev["started_at"] if prev else now)
            entry = {
                "trace_id": trace_id,
                "chat_key": chat_key,
                "chat_name": chat_name or chat_key,
                "stage": stage,
                "model": model or (prev["model"] if prev else ""),
                "detail": detail[:120],
                "trigger_text": (trigger_text or (prev["trigger_text"] if prev else ""))[:80],
                "trigger_speaker": trigger_speaker[:80],
                "trigger_uid": trigger_uid,
                "trigger_mid": trigger_mid,
                "progress": list(progress or ()),
                "catalog_count": catalog_count,
                "started_at": started,
                "updated_at": now,
                "elapsed_sec": round(max(0.0, now - float(started)), 2),
            }
            if batch is not None:
                entry["batch"] = batch
            if reply_mode:
                entry["reply_mode"] = reply_mode
            self._active_stages[trace_id] = entry
        self.emit("stage", entry)

    def clear_stage(self, trace_id: str) -> None:
        with self._lock:
            removed = self._active_stages.pop(trace_id, None)
        if removed is not None:
            self.emit("stage_clear", {"trace_id": trace_id})

    def runtime_state(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            pending_vals = list(self._pending_rooms.values())
            worker_vals = list(self._active_stages.values())
        pending = []
        for item in pending_vals:
            rem = max(0.0, float(item["trigger_at"]) - now)
            pending.append(
                {
                    "chat_key": item["chat_key"],
                    "chat_name": item["chat_name"],
                    "direct": item["direct"],
                    "remaining_sec": round(rem, 2),
                    "trigger_at": item["trigger_at"],
                    "pending_count": item["pending_count"],
                    "interval_sec": item["interval_sec"],
                    "preview": item["preview"],
                }
            )
        workers = []
        for item in worker_vals:
            workers.append(
                {
                    **item,
                    "elapsed_sec": round(max(0.0, now - float(item["started_at"])), 2),
                }
            )
        return {
            "uptime_sec": int(max(0.0, now - self.started_at)),
            "pending_rooms": pending,
            "active_workers": workers,
        }

    def _deliver_on_loop(self, envelope: dict[str, Any] | None) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(envelope)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(envelope)
                except Exception:
                    pass

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            if self._closed or not self._subscribers:
                return
            loop = self._loop
        envelope = {"type": event_type, "bot_id": self.bot_id, "ts": time.time(), **payload}
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            if loop.is_running():
                loop.call_soon_threadsafe(self._deliver_on_loop, envelope)
            return
        self._deliver_on_loop(envelope)

    def close(self) -> None:
        """Close this bus and wake all active SSE subscriber generators immediately."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._pending_rooms.clear()
            self._active_stages.clear()
            loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop and loop.is_running():
            loop.call_soon_threadsafe(self._finalize_close_on_loop)
        else:
            self._finalize_close_on_loop()

    def _finalize_close_on_loop(self) -> None:
        self._deliver_on_loop(None)
        with self._lock:
            self._subscribers.clear()


class ModelMonitorBus(BotLiveBus):
    """Global model events share the bounded, thread-safe SSE fanout."""

    def __init__(self) -> None:
        super().__init__("")

    def emit(self, event: dict[str, Any] | str, payload: dict[str, Any] | None = None) -> None:
        if isinstance(event, dict):
            super().emit(event.get("type", "model"), event)
        else:
            super().emit(event, payload or {})


class ObservabilityHub:
    """Registry of per-bot live SSE buses."""

    def __init__(self) -> None:
        self._buses: dict[str, BotLiveBus] = {}

    def bus_for(self, bot_id: str) -> BotLiveBus:
        bus = self._buses.get(bot_id)
        if bus is None or bus.closed:
            bus = self._buses[bot_id] = BotLiveBus(bot_id)
        return bus

    def remove(self, bot_id: str) -> None:
        bus = self._buses.pop(bot_id, None)
        if bus is not None:
            bus.close()
