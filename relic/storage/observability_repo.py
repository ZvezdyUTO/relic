"""Observability repository storing `event_logs`, `decision_traces`, and `telemetry` in `state.db`."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from relic.domain.trace import DecisionTrace, EventLogEntry
from relic.storage.chat_state_repo import ChatStateRepo
from relic.storage.sqlite import SQLitePool

MAX_EVENT_LOGS = 2000
MAX_DECISION_TRACES = 800
MAX_TELEMETRY_ROWS = 50_000
MAX_WRITE_BUFFER = 4096
BATCH_COMMIT_SIZE = 64
TELEMETRY_RETENTION_SEC = 7 * 86400


class ObservabilityRepo:
    """Thread-safe observability repository with bounded async batch writer and flush-on-read consistency."""

    def __init__(self, chat_repo: ChatStateRepo) -> None:
        self._chat_repo = chat_repo
        self._pool: SQLitePool | None = (
            SQLitePool(chat_repo.path, timeout=10.0, busy_timeout_ms=10000)
            if isinstance(chat_repo.path, Path)
            else None
        )
        self._counter_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._buf_cond = threading.Condition()
        self._queue: deque[tuple[str, Any]] = deque()
        self._event_writes = 0
        self._trace_writes = 0
        self._metric_writes = 0
        self._worker_started = False
        self._worker_thread: threading.Thread | None = None
        self._closed = False
        if hasattr(chat_repo, "_on_close"):
            chat_repo._on_close.append(self.close)

    def _ensure_worker_unlocked(self) -> None:
        if self._worker_started or self._closed or self._pool is None:
            return
        self._worker_started = True
        t = threading.Thread(
            target=self._batch_writer_loop,
            name="relic-obs-writer",
            daemon=True,
        )
        self._worker_thread = t
        t.start()

    def _batch_writer_loop(self) -> None:
        while True:
            with self._buf_cond:
                if not self._queue and not self._closed:
                    self._buf_cond.wait(timeout=0.2)
                if not self._queue:
                    self._worker_started = False
                    self._worker_thread = None
                    return
            try:
                self.flush()
            except Exception:
                time.sleep(0.05)

    def _enqueue(self, kind: str, item: Any) -> None:
        if self._closed:
            return
        if self._pool is None:
            # In-memory DB must execute on the shared connection under lock
            self._write_batch([((kind, item))])
            return
        with self._buf_cond:
            if self._closed:
                return
            if len(self._queue) >= MAX_WRITE_BUFFER:
                # Drop oldest metric/event under extreme backpressure, preferring to keep decision traces
                for idx, (k, _) in enumerate(self._queue):
                    if k != "trace":
                        del self._queue[idx]
                        break
                else:
                    self._queue.popleft()
            self._queue.append((kind, item))
            self._ensure_worker_unlocked()
            self._buf_cond.notify()

    def flush(self) -> None:
        """Drain all queued observability writes in batched SQLite transactions."""
        with self._flush_lock:
            while True:
                batch: list[tuple[str, Any]] = []
                with self._buf_cond:
                    while self._queue and len(batch) < BATCH_COMMIT_SIZE:
                        batch.append(self._queue.popleft())
                if not batch:
                    break
                try:
                    self._write_batch(batch)
                except Exception:
                    with self._buf_cond:
                        for item in reversed(batch):
                            if len(self._queue) < MAX_WRITE_BUFFER:
                                self._queue.appendleft(item)
                    raise

    def close(self) -> None:
        with self._buf_cond:
            self._closed = True
            worker = self._worker_thread
            self._buf_cond.notify_all()
        try:
            self.flush()
        except Exception:
            pass
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.5)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if self._pool is not None:
            with self._pool.connect() as db:
                yield db
        else:
            with self._chat_repo.lock:
                yield self._chat_repo.db

    def _write_batch(self, batch: list[tuple[str, Any]]) -> None:
        prune_ev = prune_tr = prune_tm = False
        with self._counter_lock:
            for kind, _ in batch:
                if kind == "event":
                    self._event_writes += 1
                    if self._event_writes % 100 == 0:
                        prune_ev = True
                elif kind == "trace":
                    self._trace_writes += 1
                    if self._trace_writes % 50 == 0:
                        prune_tr = True
                elif kind == "metric":
                    self._metric_writes += 1
                    if self._metric_writes % 200 == 0:
                        prune_tm = True

        with self._conn() as db:
            in_tx = db.in_transaction
            if not in_tx:
                db.execute("BEGIN IMMEDIATE")
            try:
                for kind, item in batch:
                    if kind == "event":
                        entry: EventLogEntry = item
                        cur = db.execute(
                            """
                            INSERT INTO event_logs(
                                trace_id, level, kind, chat_key, chat_name,
                                sender_id, sender_name, message_id, summary, detail_json, created_at
                            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                entry.trace_id,
                                entry.level,
                                entry.kind,
                                entry.chat_key,
                                entry.chat_name,
                                entry.sender_id,
                                entry.sender_name,
                                entry.message_id,
                                entry.summary[:500],
                                json.dumps(entry.detail or {}, ensure_ascii=False),
                                entry.created_at,
                            ),
                        )
                        entry.id = int(cur.lastrowid or 0)
                    elif kind == "trace":
                        trace: DecisionTrace = item
                        db.execute(
                            """
                            INSERT OR REPLACE INTO decision_traces(
                                trace_id, bot_id, platform, chat_key, chat_name, mode, direct,
                                trigger_mid, trigger_uid, trigger_speaker, trigger_text,
                                quoted_json, visual_tags, outcome, via, model,
                                final_bubbles_json, sticker_id, stages_json, started_at, elapsed_ms
                            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                trace.trace_id,
                                trace.bot_id,
                                trace.platform,
                                trace.chat_key,
                                trace.chat_name,
                                trace.mode,
                                1 if trace.direct else 0,
                                trace.trigger_mid,
                                trace.trigger_uid,
                                trace.trigger_speaker,
                                trace.trigger_text,
                                json.dumps(trace.quoted_message, ensure_ascii=False),
                                trace.visual_tags,
                                trace.outcome,
                                trace.via,
                                trace.model,
                                json.dumps(trace.final_bubbles, ensure_ascii=False),
                                trace.sticker_id,
                                json.dumps(trace.stages, ensure_ascii=False),
                                trace.started_at,
                                int(trace.elapsed_ms),
                            ),
                        )
                    elif kind == "metric":
                        m_name, ck, val, ts = item
                        db.execute(
                            "INSERT INTO telemetry(metric, chat_key, value, created_at) VALUES(?, ?, ?, ?)",
                            (m_name, ck, val, ts),
                        )
                if prune_ev:
                    self._prune_events_on(db)
                if prune_tr:
                    self._prune_traces_on(db)
                if prune_tm:
                    self._prune_telemetry_on(db)
                if not in_tx:
                    db.execute("COMMIT")
            except Exception:
                if db.in_transaction and not in_tx:
                    db.execute("ROLLBACK")
                raise

    def enqueue_event(self, entry: EventLogEntry) -> None:
        self._enqueue("event", entry)

    def enqueue_trace(self, trace: DecisionTrace) -> None:
        self._enqueue("trace", trace)

    def enqueue_metric(self, metric: str, chat_key: str = "", value: float = 1.0) -> None:
        self._enqueue("metric", (metric, chat_key, float(value), time.time()))

    def log_event(self, entry: EventLogEntry) -> int:
        self.enqueue_event(entry)
        self.flush()
        return entry.id

    def list_events(
        self,
        *,
        limit: int = 200,
        kind: str = "",
        chat_key: str = "",
        query: str = "",
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        capped = min(max(int(limit), 1), 500)
        clauses: list[str] = []
        params: list[Any] = []
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if chat_key:
            clauses.append("chat_key = ?")
            params.append(chat_key)
        if query:
            clauses.append("(summary LIKE ? OR sender_name LIKE ? OR chat_name LIKE ?)")
            pat = f"%{query}%"
            params.extend([pat, pat, pat])
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(capped)
        self.flush()
        with self._conn() as db:
            rows = db.execute(
                f"""
                SELECT id, trace_id, level, kind, chat_key, chat_name,
                       sender_id, sender_name, message_id, summary, detail_json, created_at,
                       EXISTS(SELECT 1 FROM media WHERE chat=event_logs.chat_key AND mid=event_logs.message_id)
                FROM event_logs
                {where_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                detail = json.loads(r[10] or "{}")
            except Exception:
                detail = {}
            out.append(
                {
                    "id": int(r[0]),
                    "trace_id": r[1],
                    "level": r[2],
                    "kind": r[3],
                    "chat_key": r[4],
                    "chat_name": r[5],
                    "sender_id": r[6],
                    "sender_name": r[7],
                    "message_id": r[8],
                    "summary": r[9],
                    "detail": detail,
                    "created_at": float(r[11]),
                    "has_media": bool(r[12]),
                }
            )
        return out

    def save_trace(self, trace: DecisionTrace) -> None:
        self.enqueue_trace(trace)
        self.flush()

    @staticmethod
    def _decode_trace_row(row: tuple[Any, ...], *, include_stages: bool = True) -> dict[str, Any]:
        stages = json.loads(row[18] or "{}")
        plan = stages.get("plan") or {}
        recall = stages.get("recall") or {}
        select = stages.get("select") or {}
        critic = stages.get("critic") or {}
        delivery = stages.get("delivery") or {}
        final_bubbles = json.loads(row[16] or "[]")
        planned_bubbles = delivery.get("planned_bubbles")
        if not isinstance(planned_bubbles, list):
            planned_bubbles = list(final_bubbles)
        item: dict[str, Any] = {
            "trace_id": row[0],
            "bot_id": row[1],
            "platform": row[2],
            "chat_key": row[3],
            "chat_name": row[4],
            "mode": row[5],
            "direct": bool(row[6]),
            "trigger_mid": row[7],
            "trigger_uid": row[8],
            "trigger_speaker": row[9],
            "trigger_text": row[10],
            "quoted_message": json.loads(row[11] or "null"),
            "visual_tags": row[12],
            "outcome": row[13],
            "via": row[14],
            "model": row[15],
            "planned_bubbles": planned_bubbles,
            "final_bubbles": final_bubbles,
            "sticker_id": row[17],
            "started_at": float(row[19]),
            "elapsed_ms": int(row[20]),
            "summary_meta": {
                "reply_intent": plan.get("reply_intent", ""),
                "mood": plan.get("mood", ""),
                "queries": plan.get("queries", []),
                "recalled": recall.get("recalled", 0),
                "candidate_count": recall.get("candidate_count", 0),
                "routes": recall.get("routes", {}),
                "tool": select.get("tool", ""),
                "critic_verdict": critic.get("verdict", "skipped"),
                "dropped_count": len(critic.get("dropped_bubbles") or []),
            },
        }
        if include_stages:
            item["stages"] = stages
        return item

    def list_traces(
        self,
        *,
        limit: int = 80,
        chat_key: str = "",
        outcome: str = "",
        mode: str = "",
        include_stages: bool = False,
    ) -> list[dict[str, Any]]:
        capped = min(max(int(limit), 1), 200)
        clauses: list[str] = []
        params: list[Any] = []
        if chat_key:
            clauses.append("chat_key = ?")
            params.append(chat_key)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(capped)
        self.flush()
        with self._conn() as db:
            rows = db.execute(
                f"""
                SELECT trace_id, bot_id, platform, chat_key, chat_name, mode, direct,
                       trigger_mid, trigger_uid, trigger_speaker, trigger_text,
                       quoted_json, visual_tags, outcome, via, model,
                       final_bubbles_json, sticker_id, stages_json, started_at, elapsed_ms
                FROM decision_traces
                {where_sql}
                ORDER BY started_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._decode_trace_row(r, include_stages=include_stages) for r in rows]

    def get_trace(self, trace_id: str) -> dict[str, Any] | None:
        self.flush()
        with self._conn() as db:
            row = db.execute(
                """
                SELECT trace_id, bot_id, platform, chat_key, chat_name, mode, direct,
                       trigger_mid, trigger_uid, trigger_speaker, trigger_text,
                       quoted_json, visual_tags, outcome, via, model,
                       final_bubbles_json, sticker_id, stages_json, started_at, elapsed_ms,
                       EXISTS(SELECT 1 FROM media WHERE chat=decision_traces.chat_key AND mid=decision_traces.trigger_mid)
                FROM decision_traces
                WHERE trace_id = ?
                """,
                (trace_id,),
            ).fetchone()
        if not row:
            return None
        return {**self._decode_trace_row(row, include_stages=True), "has_media": bool(row[21])}

    def record_metric(self, metric: str, chat_key: str = "", value: float = 1.0) -> None:
        self.enqueue_metric(metric, chat_key=chat_key, value=value)
        self.flush()

    def get_metrics_summary(self, *, window_sec: int = 86400) -> dict[str, Any]:
        self.flush()
        cutoff = time.time() - window_sec
        with self._conn() as db:
            rows = db.execute(
                """
                SELECT metric, COUNT(*), SUM(value), AVG(value)
                FROM telemetry
                WHERE created_at >= ? AND metric != 'turn_latency_ms'
                GROUP BY metric
                """,
                (cutoff,),
            ).fetchall()
            lat_rows = [
                float(r[0])
                for r in db.execute(
                    "SELECT value FROM telemetry WHERE created_at >= ? AND metric = 'turn_latency_ms' ORDER BY value ASC",
                    (cutoff,),
                ).fetchall()
            ]
            by_chat_rows = db.execute(
                """
                SELECT chat_key, metric, SUM(value)
                FROM telemetry
                WHERE created_at >= ? AND chat_key != '' AND metric != 'turn_latency_ms'
                GROUP BY chat_key, metric
                """,
                (cutoff,),
            ).fetchall()
            trace_total = int(
                db.execute(
                    "SELECT COUNT(*) FROM decision_traces WHERE started_at >= ?", (cutoff,)
                ).fetchone()[0]
            )

        counters = {str(m): int(round(total or 0)) for m, _cnt, total, _avg in rows}
        by_chat: dict[str, dict[str, int]] = {}
        for ck, m, total in by_chat_rows:
            by_chat.setdefault(str(ck), {})[str(m)] = int(round(total or 0))

        avg_ms = int(sum(lat_rows) / len(lat_rows)) if lat_rows else 0
        p95_ms = int(lat_rows[min(len(lat_rows) - 1, int(len(lat_rows) * 0.95))]) if lat_rows else 0
        return {
            "window_sec": window_sec,
            "last_24h": {
                "received": counters.get("received", 0),
                "direct": counters.get("direct", 0),
                "sent": counters.get("sent", 0),
                "dry_run": counters.get("dry_run", 0),
                "silent": counters.get("silent", 0),
                "auto_collect": counters.get("auto_collect", 0),
                "critic_revise": counters.get("critic_revise", 0),
                "critic_reject": counters.get("critic_reject", 0),
                "error": counters.get("error", 0),
                "traces": trace_total,
            },
            "latency": {
                "samples": len(lat_rows),
                "avg_ms": avg_ms,
                "p95_ms": p95_ms,
            },
            "by_chat": by_chat,
        }

    def clear_logs(self) -> None:
        self.flush()
        with self._conn() as db:
            db.execute("DELETE FROM event_logs")
            db.execute("DELETE FROM decision_traces")

    @staticmethod
    def _prune_events_on(db: sqlite3.Connection) -> None:
        db.execute(
            """
            DELETE FROM event_logs
            WHERE id NOT IN (SELECT id FROM event_logs ORDER BY id DESC LIMIT ?)
            """,
            (MAX_EVENT_LOGS,),
        )

    @staticmethod
    def _prune_traces_on(db: sqlite3.Connection) -> None:
        db.execute(
            """
            DELETE FROM decision_traces
            WHERE trace_id NOT IN (
                SELECT trace_id FROM decision_traces ORDER BY started_at DESC LIMIT ?
            )
            """,
            (MAX_DECISION_TRACES,),
        )

    @staticmethod
    def _prune_telemetry_on(db: sqlite3.Connection) -> None:
        db.execute(
            "DELETE FROM telemetry WHERE created_at < ?",
            (time.time() - TELEMETRY_RETENTION_SEC,),
        )
        db.execute(
            """
            DELETE FROM telemetry
            WHERE id NOT IN (SELECT id FROM telemetry ORDER BY id DESC LIMIT ?)
            """,
            (MAX_TELEMETRY_ROWS,),
        )
