"""Per-character chat history and media reference repository (`data/<bot_id>/state.db`)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from relic.domain.models import BOT_SPEAKER
from relic.domain.settings import MAX_PROACTIVE_INTERVAL_SECONDS
from relic.providers.media import IMAGE_ASK
from relic.storage.migrations import Migration, current_schema_version, exec_ddl_statements, run_migrations

TZ = ZoneInfo("Asia/Shanghai")
CONTEXT_LIMIT = 14
ACTIVE_CONTEXT_MIN = 8
ACTIVE_CONTEXT_GAP = 7200

LINK_RE = re.compile(
    r"(?:https?://|(?<![\w@])www\.|"
    r"(?<![a-z0-9_@.-])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|app|dev|co|cc|me|ai|tv|link|xyz)(?![a-z0-9_-]))"
    r"[^\s<>，。！？、；）】]*",
    re.IGNORECASE,
)
LINK_TOPIC_RE = re.compile(r"链接|网址|网页|超链|[Uu][Rr][Ll]")


def in_active_hours(hour: int, quiet_hours: list[int] | tuple[int, int] | None) -> bool:
    start, end = quiet_hours if quiet_hours and len(quiet_hours) == 2 else (9, 23)
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


REQUIRED_MESSAGE_COLUMNS = {
    "chat",
    "mid",
    "speaker",
    "text",
    "ts",
    "proactive",
    "reaction_to",
    "answered",
    "uid",
    "is_backfilled",
}


def _mig_v1_chat_messages_and_media(db: sqlite3.Connection) -> None:
    msg_info = db.execute("PRAGMA table_info(messages)").fetchall()
    if not msg_info:
        exec_ddl_statements(
            db,
            """
            CREATE TABLE messages(
              chat TEXT NOT NULL,
              mid TEXT NOT NULL,
              speaker TEXT,
              text TEXT,
              ts INTEGER,
              proactive INTEGER DEFAULT 0,
              reaction_to TEXT,
              answered INTEGER NOT NULL DEFAULT 0,
              uid TEXT DEFAULT '',
              is_backfilled INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(chat, mid)
            );
            CREATE INDEX idx_messages_recent ON messages(chat, ts);
            """
        )
    else:
        pk_cols = [col[1] for col in sorted(msg_info, key=lambda c: c[5]) if col[5] > 0]
        col_names = {col[1] for col in msg_info}
        has_null_keys = False
        if "chat" in col_names and "mid" in col_names:
            null_row = db.execute(
                "SELECT 1 FROM messages WHERE chat IS NULL OR mid IS NULL LIMIT 1"
            ).fetchone()
            has_null_keys = null_row is not None

        needs_rebuild = (
            pk_cols != ["chat", "mid"]
            or not {"chat", "mid", "speaker", "text", "ts"}.issubset(col_names)
            or has_null_keys
        )
        if needs_rebuild:
            chat_expr = "COALESCE(CAST(chat AS TEXT), '')" if "chat" in col_names else "''"
            mid_expr = (
                "COALESCE(CAST(mid AS TEXT), 'legacy_' || CAST(rowid AS TEXT))"
                if "mid" in col_names
                else "'legacy_' || CAST(rowid AS TEXT)"
            )
            sp_expr = "speaker" if "speaker" in col_names else "NULL"
            txt_expr = "text" if "text" in col_names else "NULL"
            ts_expr = "ts" if "ts" in col_names else "0"
            pro_expr = "COALESCE(proactive, 0)" if "proactive" in col_names else "0"
            react_expr = "reaction_to" if "reaction_to" in col_names else "NULL"
            ans_expr = "COALESCE(answered, 0)" if "answered" in col_names else "0"
            uid_expr = "COALESCE(CAST(uid AS TEXT), '')" if "uid" in col_names else "''"
            bf_expr = (
                "COALESCE(is_backfilled, 0)"
                if "is_backfilled" in col_names
                else f"CASE WHEN COALESCE({ts_expr}, 0)=0 THEN 1 ELSE 0 END"
            )
            expected_distinct = int(
                db.execute(
                    f"SELECT COUNT(*) FROM (SELECT 1 FROM messages GROUP BY {chat_expr}, {mid_expr})"
                ).fetchone()[0]
            )
            exec_ddl_statements(
                db,
                f"""
                CREATE TABLE messages_v2(
                  chat TEXT NOT NULL,
                  mid TEXT NOT NULL,
                  speaker TEXT,
                  text TEXT,
                  ts INTEGER,
                  proactive INTEGER DEFAULT 0,
                  reaction_to TEXT,
                  answered INTEGER NOT NULL DEFAULT 0,
                  uid TEXT DEFAULT '',
                  is_backfilled INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(chat, mid)
                );
                INSERT OR IGNORE INTO messages_v2(
                  chat, mid, speaker, text, ts, proactive, reaction_to, answered, uid, is_backfilled
                )
                SELECT {chat_expr}, {mid_expr}, {sp_expr}, {txt_expr}, {ts_expr},
                       {pro_expr}, {react_expr}, {ans_expr}, {uid_expr}, {bf_expr}
                FROM messages ORDER BY rowid ASC;
                """
            )
            migrated_rows = int(db.execute("SELECT COUNT(*) FROM messages_v2").fetchone()[0])
            if migrated_rows != expected_distinct:
                raise RuntimeError(
                    f"messages migration count mismatch: expected {expected_distinct}, got {migrated_rows}"
                )
            exec_ddl_statements(
                db,
                """
                DROP TABLE messages;
                ALTER TABLE messages_v2 RENAME TO messages;
                CREATE INDEX IF NOT EXISTS idx_messages_recent ON messages(chat, ts);
                """
            )
        else:
            if "proactive" not in col_names:
                db.execute("ALTER TABLE messages ADD COLUMN proactive INTEGER DEFAULT 0")
            if "reaction_to" not in col_names:
                db.execute("ALTER TABLE messages ADD COLUMN reaction_to TEXT")
            if "answered" not in col_names:
                db.execute("ALTER TABLE messages ADD COLUMN answered INTEGER NOT NULL DEFAULT 0")
            if "uid" not in col_names:
                db.execute("ALTER TABLE messages ADD COLUMN uid TEXT DEFAULT ''")
            if "is_backfilled" not in col_names:
                db.execute("ALTER TABLE messages ADD COLUMN is_backfilled INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE messages SET is_backfilled=1 WHERE COALESCE(ts,0)=0")
            db.execute("CREATE INDEX IF NOT EXISTS idx_messages_recent ON messages(chat, ts)")

    media_info = db.execute("PRAGMA table_info(media)").fetchall()
    if not media_info:
        db.execute(
            "CREATE TABLE media(chat TEXT NOT NULL, mid TEXT NOT NULL, refs TEXT NOT NULL, PRIMARY KEY(chat, mid))"
        )
    else:
        media_cols = {col[1] for col in media_info}
        if "chat" not in media_cols:
            if not {"mid", "refs"}.issubset(media_cols):
                raise RuntimeError("Legacy media table missing required mid/refs columns")
            orig_distinct = int(
                db.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM media GROUP BY COALESCE(CAST(mid AS TEXT), 'legacy_' || CAST(rowid AS TEXT)))"
                ).fetchone()[0]
            )
            exec_ddl_statements(
                db,
                """
                CREATE TABLE media_v2(
                  chat TEXT NOT NULL,
                  mid TEXT NOT NULL,
                  refs TEXT NOT NULL,
                  PRIMARY KEY(chat, mid)
                );
                CREATE TABLE IF NOT EXISTS media_legacy_unmatched(
                  mid TEXT PRIMARY KEY,
                  refs TEXT NOT NULL,
                  reason TEXT NOT NULL
                );
                INSERT OR IGNORE INTO media_v2(chat, mid, refs)
                SELECT u.only_chat, u.mid_str, COALESCE(f.refs, '[]')
                FROM media f
                JOIN (
                  SELECT mid AS mid_str, MIN(chat) AS only_chat
                  FROM messages
                  GROUP BY mid
                  HAVING COUNT(DISTINCT chat) = 1
                ) u ON u.mid_str = COALESCE(CAST(f.mid AS TEXT), 'legacy_' || CAST(f.rowid AS TEXT));

                INSERT OR IGNORE INTO media_legacy_unmatched(mid, refs, reason)
                SELECT
                  COALESCE(CAST(f.mid AS TEXT), 'legacy_' || CAST(f.rowid AS TEXT)) AS f_mid,
                  COALESCE(f.refs, '[]'),
                  CASE
                    WHEN EXISTS (SELECT 1 FROM messages m WHERE m.mid = COALESCE(CAST(f.mid AS TEXT), 'legacy_' || CAST(f.rowid AS TEXT)))
                    THEN 'ambiguous_multiple_chats'
                    ELSE 'orphan_no_matching_message'
                  END
                FROM media f
                WHERE NOT EXISTS (
                  SELECT 1 FROM media_v2 v
                  WHERE v.mid = COALESCE(CAST(f.mid AS TEXT), 'legacy_' || CAST(f.rowid AS TEXT))
                );
                """
            )
            migrated_m = int(db.execute("SELECT COUNT(*) FROM media_v2").fetchone()[0])
            quarantined_m = int(
                db.execute("SELECT COUNT(*) FROM media_legacy_unmatched").fetchone()[0]
            )
            if migrated_m + quarantined_m < orig_distinct:
                raise RuntimeError(
                    f"media migration count mismatch: expected {orig_distinct}, got {migrated_m} + {quarantined_m}"
                )
            exec_ddl_statements(
                db,
                """
                DROP TABLE media;
                ALTER TABLE media_v2 RENAME TO media;
                """
            )


def _mig_v2_observability_tables(db: sqlite3.Connection) -> None:
    exec_ddl_statements(
        db,
        """
        CREATE TABLE IF NOT EXISTS event_logs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id TEXT NOT NULL DEFAULT '',
            level TEXT NOT NULL DEFAULT 'info',
            kind TEXT NOT NULL,
            chat_key TEXT NOT NULL DEFAULT '',
            chat_name TEXT NOT NULL DEFAULT '',
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL,
            detail_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_event_logs_created ON event_logs(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_event_logs_chat ON event_logs(chat_key, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_event_logs_kind ON event_logs(kind, created_at DESC);

        CREATE TABLE IF NOT EXISTS decision_traces(
            trace_id TEXT PRIMARY KEY,
            bot_id TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'onebot_v11',
            chat_key TEXT NOT NULL,
            chat_name TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'live',
            direct INTEGER NOT NULL DEFAULT 1,
            trigger_mid TEXT NOT NULL DEFAULT '',
            trigger_uid TEXT NOT NULL DEFAULT '',
            trigger_speaker TEXT NOT NULL DEFAULT '',
            trigger_text TEXT NOT NULL DEFAULT '',
            quoted_json TEXT NOT NULL DEFAULT 'null',
            visual_tags TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL,
            via TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            final_bubbles_json TEXT NOT NULL DEFAULT '[]',
            sticker_id TEXT NOT NULL DEFAULT '',
            stages_json TEXT NOT NULL DEFAULT '{}',
            started_at REAL NOT NULL,
            elapsed_ms INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_traces_started ON decision_traces(started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_traces_chat ON decision_traces(chat_key, started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_traces_outcome ON decision_traces(outcome, started_at DESC);

        CREATE TABLE IF NOT EXISTS telemetry(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            metric TEXT NOT NULL,
            chat_key TEXT NOT NULL DEFAULT '',
            value REAL NOT NULL DEFAULT 1.0,
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_telemetry_time ON telemetry(created_at);
        CREATE INDEX IF NOT EXISTS idx_telemetry_metric_time ON telemetry(metric, created_at);
        """
    )


def _mig_v3_repair_columns_and_private_group_collision(db: sqlite3.Connection) -> None:
    msg_cols = {col[1] for col in db.execute("PRAGMA table_info(messages)").fetchall()}
    if "uid" not in msg_cols:
        db.execute("ALTER TABLE messages ADD COLUMN uid TEXT DEFAULT ''")
    if "is_backfilled" not in msg_cols:
        db.execute("ALTER TABLE messages ADD COLUMN is_backfilled INTEGER NOT NULL DEFAULT 0")
    if "proactive" not in msg_cols:
        db.execute("ALTER TABLE messages ADD COLUMN proactive INTEGER DEFAULT 0")
    if "reaction_to" not in msg_cols:
        db.execute("ALTER TABLE messages ADD COLUMN reaction_to TEXT")
    if "answered" not in msg_cols:
        db.execute("ALTER TABLE messages ADD COLUMN answered INTEGER NOT NULL DEFAULT 0")
    # Isolate any historical group-proactive message that collided with a `private:` chat key
    db.execute(
        "UPDATE OR IGNORE messages SET chat = 'group_migrated:' || chat "
        "WHERE LOWER(chat) LIKE 'private:%' AND COALESCE(proactive, 0) = 1"
    )


def _mig_v4_rate_events_ledger(db: sqlite3.Connection) -> None:
    exec_ddl_statements(
        db,
        """
        CREATE TABLE IF NOT EXISTS rate_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat TEXT NOT NULL,
            kind TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 1,
            ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rate_events_kind_ts ON rate_events(kind, ts);
        CREATE INDEX IF NOT EXISTS idx_rate_events_chat_kind_ts ON rate_events(chat, kind, ts);
        """
    )


STATE_DB_MIGRATIONS = [
    Migration(1, "composite_chat_messages_and_media", _mig_v1_chat_messages_and_media),
    Migration(2, "observability_events_traces_telemetry", _mig_v2_observability_tables),
    Migration(3, "repair_columns_and_private_group_collision", _mig_v3_repair_columns_and_private_group_collision),
    Migration(4, "rate_events_ledger", _mig_v4_rate_events_ledger),
]


class ChatStateRepo:
    """Thread-safe full-history local message store with strict per-chat composite keys."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path) if str(path) != ":memory:" else path
        if isinstance(self.path, Path):
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._on_close: list[Any] = []
        self.db = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            timeout=5.0,
            check_same_thread=False,
        )
        try:
            with self._lock:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA busy_timeout=5000")
                run_migrations(self.db, STATE_DB_MIGRATIONS)
        except Exception:
            self._closed = True
            self.db.close()
            raise

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def closed(self) -> bool:
        return self._closed

    def schema_version(self) -> int:
        with self._lock:
            return current_schema_version(self.db)

    def close(self) -> None:
        callbacks = list(self._on_close)
        self._on_close.clear()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass
        with self._lock:
            if not self._closed:
                self._closed = True
                self.db.close()

    def add(
        self,
        mid: str,
        chat: str,
        speaker: str,
        text: str,
        proactive: bool = False,
        ts: int | None = None,
        uid: str = "",
    ) -> int:
        stamp = int(ts) if ts is not None else int(time.time())
        with self._lock:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO messages(chat,mid,speaker,text,ts,proactive,reaction_to,uid,is_backfilled) "
                "VALUES (?,?,?,?,?,?,NULL,?,0)",
                (str(chat), str(mid), speaker, text, stamp, int(bool(proactive)), str(uid or "")),
            ).rowcount
            if inserted:
                return 1
            upgraded = self.db.execute(
                """UPDATE messages
                   SET speaker=?, text=?, ts=?, proactive=?, uid=?, is_backfilled=0
                   WHERE chat=? AND mid=? AND is_backfilled=1""",
                (speaker, text, stamp, int(bool(proactive)), str(uid or ""), str(chat), str(mid)),
            ).rowcount
            return upgraded

    def add_media(self, chat: str, mid: str, files: list[tuple[str, str]]) -> None:
        if files:
            with self._lock:
                self.db.execute(
                    "INSERT OR IGNORE INTO media(chat, mid, refs) VALUES (?, ?, ?)",
                    (str(chat), str(mid), json.dumps(files)),
                )

    def cache_external_message(
        self,
        mid: str,
        chat: str,
        speaker: str,
        text: str,
        *,
        ts: int = 0,
        uid: str = "",
        files: list[tuple[str, str]] | None = None,
    ) -> None:
        stamp = int(ts) if ts and ts > 0 else 0
        with self._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO messages(chat,mid,speaker,text,ts,proactive,reaction_to,uid,is_backfilled) "
                "VALUES (?,?,?,?,?,0,NULL,?,1)",
                (str(chat), str(mid), speaker, text, stamp, str(uid or "")),
            )
            if files:
                self.db.execute(
                    "INSERT OR IGNORE INTO media(chat, mid, refs) VALUES (?, ?, ?)",
                    (str(chat), str(mid), json.dumps(files)),
                )

    def backfill_messages(self, chat: str, records: Iterable[dict[str, Any]]) -> int:
        """Admit history to the timeline without consuming pending live messages."""
        added = 0
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for record in records:
                mid = str(record.get("mid") or "").strip()
                text = str(record.get("text") or "").strip()
                try:
                    ts = int(record.get("ts") or 0)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not mid or not text or isinstance(record.get("ts"), bool) or not 0 < ts < 2**63:
                    continue
                speaker = str(record.get("speaker") or "")
                uid = str(record.get("uid") or "")
                inserted = self.db.execute(
                    """INSERT OR IGNORE INTO messages
                       (chat,mid,speaker,text,ts,proactive,reaction_to,answered,uid,is_backfilled)
                       VALUES (?, ?, ?, ?, ?, 0, NULL, 1, ?, 0)""",
                    (chat, mid, speaker, text, ts, uid),
                ).rowcount
                if not inserted:
                    inserted = self.db.execute(
                        """UPDATE messages
                           SET speaker=?, text=?, ts=?, uid=?, is_backfilled=0, answered=1
                           WHERE chat=? AND mid=? AND is_backfilled=1""",
                        (speaker, text, ts, uid, chat, mid),
                    ).rowcount
                added += inserted
                if files := record.get("files"):
                    self.add_media(chat, mid, files)
        return added

    def last_other_utterance(
        self,
        chat: str,
        exclude_uid: str,
        exclude_mid: str,
        *,
        target_ts: int | None = None,
        max_age: int = 300,
    ) -> tuple[str, str, str, str] | None:
        with self._lock:
            cur = self.db.execute(
                "SELECT ts, rowid FROM messages WHERE chat=? AND mid=?",
                (str(chat), str(exclude_mid)),
            ).fetchone()
            bound_ts = int(target_ts) if target_ts else (int(cur[0]) if cur and cur[0] else int(time.time()))
            bound_rowid = cur[1] if cur else None
            if bound_rowid is not None:
                row = self.db.execute(
                    """SELECT mid, speaker, text, ts, uid FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ?
                         AND ts > 0 AND (ts < ? OR (ts = ? AND rowid < ?))
                       ORDER BY ts DESC, rowid DESC LIMIT 1""",
                    (str(chat), str(exclude_mid), bound_ts, bound_ts, bound_rowid),
                ).fetchone()
            else:
                row = self.db.execute(
                    """SELECT mid, speaker, text, ts, uid FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ?
                         AND ts > 0 AND ts <= ?
                       ORDER BY ts DESC, rowid DESC LIMIT 1""",
                    (str(chat), str(exclude_mid), bound_ts),
                ).fetchone()
        if not row:
            return None
        mid, speaker, text, ts, uid = row
        if speaker == BOT_SPEAKER or not uid or (exclude_uid and uid == str(exclude_uid)):
            return None
        if bound_ts - int(ts) > max_age:
            return None
        return mid, speaker, text, uid

    def parent_with_uid(self, chat: str, mid: str) -> tuple[str, str, str, str] | None:
        with self._lock:
            return self.db.execute(
                "SELECT mid, speaker, text, uid FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                (str(chat), str(mid)),
            ).fetchone()

    def parent(self, chat: str, mid: str) -> tuple[str, str, str] | None:
        with self._lock:
            return self.db.execute(
                "SELECT mid, speaker, text FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                (str(chat), str(mid)),
            ).fetchone()

    def media_for(
        self,
        chat: str,
        target: str | None,
        quote: str | None,
        question: str,
    ) -> tuple[str, list[tuple[str, str]]] | None:
        base = "SELECT m.mid, f.refs FROM messages m JOIN media f ON m.chat=f.chat AND m.mid=f.mid WHERE m.chat=? AND "
        with self._lock:
            for mid in (target, quote):
                if mid:
                    hit = self.db.execute(base + "m.mid=?", (str(chat), str(mid))).fetchone()
                    if hit:
                        return hit[0], [tuple(x) for x in json.loads(hit[1])]
            if not quote and target and IMAGE_ASK.search(question):
                now = int(time.time())
                hit = self.db.execute(
                    base
                    + "m.is_backfilled=0 AND m.ts>=? AND m.rowid < (SELECT rowid FROM messages WHERE chat=? AND mid=?) "
                    "ORDER BY m.ts DESC, m.rowid DESC LIMIT 1",
                    (str(chat), now - 300, str(chat), str(target)),
                ).fetchone()
                if hit:
                    return hit[0], [tuple(x) for x in json.loads(hit[1])]
        return None

    def answered(self, chat: str, mid: str) -> bool:
        with self._lock:
            return (
                self.db.execute(
                    "SELECT 1 FROM messages WHERE chat=? AND mid=? AND answered=1",
                    (str(chat), str(mid)),
                ).fetchone()
                is not None
            )

    def message_uid(self, chat: str, mid: str) -> str:
        with self._lock:
            row = self.db.execute(
                "SELECT uid FROM messages WHERE chat=? AND mid=?",
                (str(chat), str(mid)),
            ).fetchone()
        return str(row[0] or "") if row else ""

    def record_sent_bubble(
        self,
        *,
        chat: str,
        mid: str,
        text: str,
        proactive: bool = False,
        mark_target: str | None = None,
        ts: int | None = None,
    ) -> None:
        """Atomically mark trigger answered and insert sent bot bubble in a single state.db transaction."""
        stamp = int(ts) if ts is not None else int(time.time())
        with self._lock:
            in_tx = self.db.in_transaction
            if not in_tx:
                self.db.execute("BEGIN IMMEDIATE")
            try:
                if mark_target:
                    self.db.execute(
                        "UPDATE messages SET answered=1 WHERE chat=? AND mid=?",
                        (str(chat), str(mark_target)),
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO messages(chat,mid,speaker,text,ts,proactive,reaction_to,uid,is_backfilled) "
                    "VALUES (?,?,?,?,?,?,NULL,'',0)",
                    (str(chat), str(mid), BOT_SPEAKER, text, stamp, int(bool(proactive))),
                )
                self.db.execute(
                    """UPDATE messages
                       SET speaker=?, text=?, ts=?, proactive=?, uid='', is_backfilled=0
                       WHERE chat=? AND mid=? AND is_backfilled=1""",
                    (BOT_SPEAKER, text, stamp, int(bool(proactive)), str(chat), str(mid)),
                )
                if not in_tx:
                    self.db.execute("COMMIT")
            except Exception:
                if self.db.in_transaction and not in_tx:
                    self.db.execute("ROLLBACK")
                raise

    def mark_answered(self, chat: str, trigger: str | None, target: str | None = None) -> None:
        ids = [str(x) for x in (trigger, target) if x]
        if not ids:
            return
        with self._lock:
            self.db.execute(
                "UPDATE messages SET answered=1 WHERE chat=? AND mid IN (" + ",".join("?" for _ in ids) + ")",
                [str(chat), *ids],
            )

    def recent(
        self,
        chat: str,
        through: str | None = None,
        *,
        group: bool = False,
        limit: int = CONTEXT_LIMIT,
        min_keep: int = ACTIVE_CONTEXT_MIN,
        window_secs: int = ACTIVE_CONTEXT_GAP,
    ) -> list[tuple[str, str, str]]:
        target_row: tuple[str, str, str, Any] | None = None
        target_rowid: int | None = None
        with self._lock:
            if through is not None:
                hit = self.db.execute(
                    "SELECT mid, speaker, text, ts, rowid FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                    (str(chat), str(through)),
                ).fetchone()
                if not hit:
                    return []
                target_row = (hit[0], hit[1], hit[2], hit[3])
                target_rowid = hit[4]

            bg_limit = max(0, limit - 1) if target_row is not None else limit
            if target_row is not None:
                t_ts = int(target_row[3] or 0)
                if t_ts > 0:
                    raw_bg = self.db.execute(
                        """SELECT mid, speaker, text, ts FROM messages
                           WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ?
                             AND (ts < ? OR (ts = ? AND rowid < ?))
                           ORDER BY ts DESC, rowid DESC LIMIT ?""",
                        (str(chat), str(through), t_ts, t_ts, target_rowid, bg_limit),
                    ).fetchall()[::-1]
                else:
                    raw_bg = self.db.execute(
                        """SELECT mid, speaker, text, ts FROM messages
                           WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ? AND rowid <= ?
                           ORDER BY ts DESC, rowid DESC LIMIT ?""",
                        (str(chat), str(through), target_rowid, bg_limit),
                    ).fetchall()[::-1]
            else:
                raw_bg = self.db.execute(
                    """SELECT mid, speaker, text, ts FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0
                       ORDER BY ts DESC, rowid DESC LIMIT ?""",
                    (str(chat), bg_limit),
                ).fetchall()[::-1]

        if group:
            if target_row is not None:
                raw_bg = [
                    r
                    for r in raw_bg
                    if not LINK_RE.search(r[2]) and not (r[1] == BOT_SPEAKER and LINK_TOPIC_RE.search(r[2]))
                ]
            elif len(raw_bg) > 1:
                raw_bg = [
                    r
                    for r in raw_bg[:-1]
                    if not LINK_RE.search(r[2]) and not (r[1] == BOT_SPEAKER and LINK_TOPIC_RE.search(r[2]))
                ] + raw_bg[-1:]

        combined = [*raw_bg, target_row] if target_row is not None else raw_bg
        if len(combined) > min_keep and window_secs > 0:
            start_idx = len(combined) - min_keep
            while start_idx > 0:
                older_ts = int(combined[start_idx - 1][3] or 0)
                newer_ts = int(combined[start_idx][3] or 0)
                if older_ts > 0 and newer_ts > 0 and (newer_ts - older_ts) > window_secs:
                    break
                start_idx -= 1
            combined = combined[start_idx:]

        return [(mid, speaker, text) for mid, speaker, text, _ in combined]

    def context_around(
        self,
        chat: str,
        anchor_mid: str,
        *,
        before: int = 4,
        after: int = 2,
        group: bool = False,
    ) -> list[tuple[str, str, str]]:
        """Fetch a small window centered on a distant quoted message so @-reply context stays intact."""
        if not anchor_mid:
            return []
        with self._lock:
            hit = self.db.execute(
                "SELECT mid, speaker, text, ts, rowid FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                (str(chat), str(anchor_mid)),
            ).fetchone()
            if not hit:
                return []
            a_mid, a_speaker, a_text, a_ts, a_rowid = hit
            t_ts = int(a_ts or 0)
            if t_ts > 0:
                prev_rows = self.db.execute(
                    """SELECT mid, speaker, text FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ?
                         AND (ts < ? OR (ts = ? AND rowid < ?))
                       ORDER BY ts DESC, rowid DESC LIMIT ?""",
                    (str(chat), str(a_mid), t_ts, t_ts, a_rowid, max(0, int(before))),
                ).fetchall()[::-1]
                next_rows = self.db.execute(
                    """SELECT mid, speaker, text FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ?
                         AND (ts > ? OR (ts = ? AND rowid > ?))
                       ORDER BY ts ASC, rowid ASC LIMIT ?""",
                    (str(chat), str(a_mid), t_ts, t_ts, a_rowid, max(0, int(after))),
                ).fetchall()
            else:
                prev_rows = self.db.execute(
                    """SELECT mid, speaker, text FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ? AND rowid < ?
                       ORDER BY rowid DESC LIMIT ?""",
                    (str(chat), str(a_mid), a_rowid, max(0, int(before))),
                ).fetchall()[::-1]
                next_rows = self.db.execute(
                    """SELECT mid, speaker, text FROM messages
                       WHERE chat=? AND reaction_to IS NULL AND is_backfilled=0 AND mid != ? AND rowid > ?
                       ORDER BY rowid ASC LIMIT ?""",
                    (str(chat), str(a_mid), a_rowid, max(0, int(after))),
                ).fetchall()

        if group:
            prev_rows = [
                r for r in prev_rows
                if not LINK_RE.search(r[2]) and not (r[1] == BOT_SPEAKER and LINK_TOPIC_RE.search(r[2]))
            ]
            next_rows = [
                r for r in next_rows
                if not LINK_RE.search(r[2]) and not (r[1] == BOT_SPEAKER and LINK_TOPIC_RE.search(r[2]))
            ]
        return [
            *[(str(m), str(s), str(t)) for m, s, t in prev_rows],
            (str(a_mid), str(a_speaker), str(a_text)),
            *[(str(m), str(s), str(t)) for m, s, t in next_rows],
        ]

    def timing(
        self, chat: str, rows: list[tuple[str, str, str]]
    ) -> tuple[dict[str, int], int | None] | None:
        now = int(time.time())
        if not rows:
            return None
        ids = [mid for mid, _, _ in rows]
        with self._lock:
            stamps = self.db.execute(
                "SELECT mid, ts FROM messages WHERE chat=? AND mid IN (" + ",".join("?" for _ in ids) + ")",
                [str(chat), *ids],
            ).fetchall()
            last = self.db.execute(
                "SELECT max(ts) FROM messages WHERE chat=? AND proactive=1", (str(chat),)
            ).fetchone()[0]
        ages = {mid: max(0, now - ts) for mid, ts in stamps if ts and ts > 0}
        return ages, max(0, now - last) if last is not None else None

    def can_interject(
        self,
        chat: str,
        now: float,
        continuing: bool = False,
        interval: int = 180,
        quiet_hours: list[int] | tuple[int, int] | None = None,
    ) -> bool:
        if interval <= 0:
            return False
        d = datetime.fromtimestamp(now, TZ)
        if not in_active_hours(d.hour, quiet_hours):
            return False
        if continuing:
            return True
        with self._lock:
            return not self.db.execute(
                "SELECT 1 FROM rate_events WHERE chat=?1 AND kind='proactive_watermark' AND ts>?2 "
                "UNION ALL SELECT 1 FROM messages WHERE chat=?1 AND proactive=1 AND ts>?2 "
                "AND reaction_to IS NULL LIMIT 1",
                (str(chat), now - interval),
            ).fetchone()

    def last_proactive_watermark(self, chat: str) -> float:
        with self._lock:
            row = self.db.execute(
                "SELECT MAX(ts) FROM ("
                "SELECT MAX(ts) AS ts FROM rate_events WHERE chat=?1 AND kind='proactive_watermark' "
                "UNION ALL SELECT MAX(ts) FROM messages WHERE chat=?1 AND proactive=1 AND reaction_to IS NULL)",
                (str(chat),),
            ).fetchone()
            return float(row[0] or 0.0)

    def record_proactive_watermark(self, chat: str, ts: float | None = None) -> None:
        self.record_rate_event(chat, "proactive_watermark", ts=ts)

    # ---- Hourly rate-limit & mention-suppression ledger ----
    def record_rate_event(
        self,
        chat: str,
        kind: str,
        *,
        count: int = 1,
        ts: float | None = None,
    ) -> None:
        stamp = float(ts) if ts is not None else time.time()
        with self._lock:
            self.db.execute(
                "INSERT INTO rate_events(chat, kind, count, ts) VALUES (?, ?, ?, ?)",
                (str(chat), str(kind), max(1, int(count)), stamp),
            )
            if kind == "proactive_watermark":
                # A late write from an older turn must never move the cooldown backwards.
                self.db.execute(
                    "DELETE FROM rate_events WHERE chat=?1 AND kind='proactive_watermark' AND id != ("
                    "SELECT id FROM rate_events WHERE chat=?1 AND kind='proactive_watermark' "
                    "ORDER BY ts DESC, id DESC LIMIT 1)",
                    (str(chat),),
                )
            self.db.execute(
                "DELETE FROM rate_events WHERE ts < ? AND (kind != 'proactive_watermark' OR ts < ?)",
                (stamp - 86400.0, stamp - MAX_PROACTIVE_INTERVAL_SECONDS),
            )

    def hourly_usage(self, chat: str, now: float | None = None) -> dict[str, int]:
        cutoff = (float(now) if now is not None else time.time()) - 3600.0
        chat_str = str(chat)
        with self._lock:
            chat_turns = int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE chat=? AND kind IN ('direct_turn', 'proactive_turn') AND ts > ?",
                    (chat_str, cutoff),
                ).fetchone()[0]
            )
            chat_proactive_turns = int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE chat=? AND kind='proactive_turn' AND ts > ?",
                    (chat_str, cutoff),
                ).fetchone()[0]
            )
            global_turns = int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE kind IN ('direct_turn', 'proactive_turn') AND ts > ?",
                    (cutoff,),
                ).fetchone()[0]
            )
            chat_bubbles = int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE chat=? AND kind='bubble' AND ts > ?",
                    (chat_str, cutoff),
                ).fetchone()[0]
            )
        return {
            "chat_turns": chat_turns,
            "chat_proactive_turns": chat_proactive_turns,
            "global_turns": global_turns,
            "chat_bubbles": chat_bubbles,
        }

    def recent_mentions(self, chat: str, window_sec: int, now: float | None = None) -> int:
        cutoff = (float(now) if now is not None else time.time()) - max(60, int(window_sec))
        with self._lock:
            return int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE chat=? AND kind='mention' AND ts > ?",
                    (str(chat), cutoff),
                ).fetchone()[0]
            )

    def bot_peer_usage(self, chat: str, now: float | None = None) -> tuple[int, float]:
        """Return (replies_last_hour, last_reply_ts) for bot-peer triggered replies in this chat."""
        now_f = float(now) if now is not None else time.time()
        cutoff = now_f - 3600.0
        chat_str = str(chat)
        with self._lock:
            row = self.db.execute(
                "SELECT COALESCE(SUM(count), 0), COALESCE(MAX(ts), 0.0) FROM rate_events "
                "WHERE chat=? AND kind='bot_peer_reply' AND ts > ?",
                (chat_str, cutoff),
            ).fetchone()
            return int(row[0] or 0), float(row[1] or 0.0)

    def rate_snapshot(
        self,
        *,
        mention_window_sec: int = 3600,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts_now = float(now) if now is not None else time.time()
        hour_cut = ts_now - 3600.0
        mention_cut = ts_now - max(60, int(mention_window_sec))
        with self._lock:
            global_turns = int(
                self.db.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM rate_events "
                    "WHERE kind IN ('direct_turn', 'proactive_turn') AND ts > ?",
                    (hour_cut,),
                ).fetchone()[0]
            )
            rows = self.db.execute(
                "SELECT chat, kind, COALESCE(SUM(count), 0) FROM rate_events "
                "WHERE kind IN ('direct_turn', 'proactive_turn', 'bubble') AND ts > ? "
                "GROUP BY chat, kind",
                (hour_cut,),
            ).fetchall()
            mention_rows = self.db.execute(
                "SELECT chat, COALESCE(SUM(count), 0) FROM rate_events "
                "WHERE kind='mention' AND ts > ? GROUP BY chat",
                (mention_cut,),
            ).fetchall()
        by_chat: dict[str, dict[str, int]] = {}
        for c, kind, cnt in rows:
            entry = by_chat.setdefault(
                str(c),
                {"chat_turns": 0, "chat_proactive_turns": 0, "chat_bubbles": 0, "recent_mentions": 0},
            )
            n = int(cnt)
            if kind == "direct_turn":
                entry["chat_turns"] += n
            elif kind == "proactive_turn":
                entry["chat_turns"] += n
                entry["chat_proactive_turns"] += n
            elif kind == "bubble":
                entry["chat_bubbles"] += n
        for c, cnt in mention_rows:
            entry = by_chat.setdefault(
                str(c),
                {"chat_turns": 0, "chat_proactive_turns": 0, "chat_bubbles": 0, "recent_mentions": 0},
            )
            entry["recent_mentions"] = int(cnt)
        return {"global_turns": global_turns, "by_chat": by_chat}


Store = ChatStateRepo
