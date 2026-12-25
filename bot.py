"""Full-history local QQ store, strict group whitelist, instant @ reply, and quote resolution."""

import asyncio
import json
import re
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from engine import BOT_SPEAKER, CONTEXT_LIMIT, OWNER_SPEAKER
from importer import _is_usable_message, clean_text
from media import IMAGE_ASK, save_sticker_bytes, sticker_text
from napcat import parse_onebot_message
from panel_store import digest
from retrieval import CANDIDATE_LIMIT, COOLDOWN, diversify_candidates, hybrid_recall, vector_model_key

TZ = ZoneInfo("Asia/Shanghai")
NAME = BOT_SPEAKER
DIRECT_DELAY = 0.2
GROUP_PAUSE = 3.5
WINDOW_SECONDS = 300
MAX_PER_KIND = 8
ACTIVE_CONTEXT_MIN = 12
ACTIVE_CONTEXT_GAP = 7200

LINK = re.compile(
    r"(?:https?://|(?<![\w@])www\.|"
    r"(?<![a-z0-9_@.-])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|app|dev|co|cc|me|ai|tv|link|xyz)(?![a-z0-9_-]))"
    r"[^\s<>，。！？、；）】]*",
    re.IGNORECASE,
)
LINK_TOPIC = re.compile(r"链接|网址|网页|超链|[Uu][Rr][Ll]")
STOP_TURN = re.compile(
    r"^[，,。!！\s]*(?:别叫|不要叫|别回了|不用回了?|别再回了|别说了|别接话|别追问|别再问了)(?:[啊啦了吧]*)(?:$|[，,。!！\s])"
)


def _retrieval_query(text, bot_name):
    """Strip leading bot addressing for clean corpus lookup."""
    s = (text or "").strip()
    if bot_name:
        cleaned = re.sub(
            r"^(?:@?" + re.escape(bot_name) + r")[\s,，:：]+",
            "",
            s,
            flags=re.IGNORECASE,
        ).strip()
        if cleaned:
            s = cleaned
    return s


async def search_corpus_for_rows(
    panel,
    rows,
    engine,
    direct,
    config,
    chat,
    top_k=CANDIDATE_LIMIT,
    *,
    exclude_current=False,
    quoted_message=None,
    visual=None,
    timing=None,
):
    """Shared 5-route hybrid retrieval, cooldown filtering, and MMR diversification."""
    meta = dict(
        queries=[],
        mood="",
        routes=dict(hyde=0, act=0, vector=0, raw=0, exploration=0, lexical=0),
        context_count=min(len(rows), CONTEXT_LIMIT),
        candidate_count=0,
        route_count=0,
        recalled=0,
        cooldown_filtered=0,
        fresh_count=0,
    )
    if not panel or not rows or not await asyncio.to_thread(panel.has_corpus):
        return [], meta
    query = _retrieval_query(rows[-1][2], engine.name)
    quoted_text = (
        _retrieval_query(quoted_message[1], engine.name)
        if (quoted_message and quoted_message[1])
        else ""
    )
    previous = _retrieval_query(rows[-2][2], engine.name) if len(rows) > 1 else ""
    plan = await engine.plan_retrieval(
        rows, direct, config, quoted_message=quoted_message, visual=visual, timing=timing
    )
    meta.update(plan)
    for k in ("reply_intent", "mood"):
        if plan.get(k):
            config[k] = plan[k]
    client, model = engine.embedding_provider()
    base_url = engine.embedding_base_url() if hasattr(engine, "embedding_base_url") else ""
    vkey = vector_model_key(base_url, model) if model else ""
    usage = await asyncio.to_thread(panel.get_usage_map, chat)
    pool = await hybrid_recall(
        panel,
        query,
        **plan,
        previous=previous,
        quoted_text=quoted_text,
        usage=usage,
        client=client,
        embedding_model=model,
        vector_key=vkey,
        meta=meta,
    )
    now = time.time()
    cooling = {key for key, info in usage.items() if now - info["last_used_ts"] < COOLDOWN}
    if cooling:
        config["cooling"] = cooling
    ages = timing[0] if timing else {}
    recent = [
        t
        for mid, who, t in rows[-8:]
        if who == BOT_SPEAKER and (ages.get(mid, 0) < COOLDOWN)
    ]
    exclude = {clean_text(query)} if (exclude_current and query) else ()
    hits = await asyncio.to_thread(
        diversify_candidates,
        pool,
        usage,
        now=now,
        top_k=top_k,
        recent=recent,
        exclude=exclude,
        query=query,
        penalize_echo=bool(engine.model),
        meta=meta,
    )
    meta["candidate_count"] = len(hits)
    return hits, meta


def in_active_hours(hour, quiet_hours):
    start, end = quiet_hours if quiet_hours and len(quiet_hours) == 2 else (9, 23)
    if start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


class Store:
    """Thread-safe full-history local message store with strict per-chat composite keys."""

    def __init__(self, path):
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, timeout=3.0, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=3000")
        self._init_or_migrate()

    def _init_or_migrate(self):
        with self._lock:
            msg_info = self.db.execute("PRAGMA table_info(messages)").fetchall()
            if not msg_info:
                self.db.executescript(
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
                if pk_cols != ["chat", "mid"]:
                    has_uid = "uid" in col_names
                    has_bf = "is_backfilled" in col_names
                    bf_expr = (
                        "COALESCE(is_backfilled,0)"
                        if has_bf
                        else "CASE WHEN COALESCE(ts,0)=0 THEN 1 ELSE 0 END"
                    )
                    self.db.executescript(
                        f"""
                        BEGIN IMMEDIATE;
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
                        SELECT COALESCE(chat,''), CAST(mid AS TEXT), speaker, text, ts, proactive,
                               reaction_to, answered,
                               {"COALESCE(uid,'')" if has_uid else "''"},
                               {bf_expr}
                        FROM messages ORDER BY rowid ASC;
                        DROP TABLE messages;
                        ALTER TABLE messages_v2 RENAME TO messages;
                        CREATE INDEX idx_messages_recent ON messages(chat, ts);
                        COMMIT;
                        """
                    )
                elif "is_backfilled" not in col_names:
                    self.db.execute(
                        "ALTER TABLE messages ADD COLUMN is_backfilled INTEGER NOT NULL DEFAULT 0"
                    )
                    self.db.execute("UPDATE messages SET is_backfilled=1 WHERE COALESCE(ts,0)=0")

            media_info = self.db.execute("PRAGMA table_info(media)").fetchall()
            if not media_info:
                self.db.execute(
                    "CREATE TABLE media(chat TEXT NOT NULL, mid TEXT NOT NULL, refs TEXT NOT NULL, PRIMARY KEY(chat, mid))"
                )
            else:
                media_cols = {col[1] for col in media_info}
                if "chat" not in media_cols:
                    self.db.executescript(
                        """
                        BEGIN IMMEDIATE;
                        CREATE TABLE media_v2(
                          chat TEXT NOT NULL,
                          mid TEXT NOT NULL,
                          refs TEXT NOT NULL,
                          PRIMARY KEY(chat, mid)
                        );
                        INSERT OR IGNORE INTO media_v2(chat, mid, refs)
                        SELECT m.chat, f.mid, f.refs FROM media f JOIN messages m ON m.mid = f.mid;
                        DROP TABLE media;
                        ALTER TABLE media_v2 RENAME TO media;
                        COMMIT;
                        """
                    )

    def add(self, mid, chat, speaker, text, proactive=False, ts=None, uid=""):
        stamp = int(ts) if ts is not None else int(time.time())
        with self._lock:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO messages(chat,mid,speaker,text,ts,proactive,reaction_to,uid,is_backfilled) "
                "VALUES (?,?,?,?,?,?,NULL,?,0)",
                (str(chat), str(mid), speaker, text, stamp, int(bool(proactive)), str(uid or "")),
            ).rowcount
            if inserted:
                return 1
            # If the message had been backfilled early via get_msg, promote it to a real live record.
            upgraded = self.db.execute(
                """UPDATE messages
                   SET speaker=?, text=?, ts=?, proactive=?, uid=?, is_backfilled=0
                   WHERE chat=? AND mid=? AND is_backfilled=1""",
                (speaker, text, stamp, int(bool(proactive)), str(uid or ""), str(chat), str(mid)),
            ).rowcount
            return upgraded

    def add_media(self, chat, mid, files):
        if files:
            with self._lock:
                self.db.execute(
                    "INSERT OR IGNORE INTO media(chat, mid, refs) VALUES (?, ?, ?)",
                    (str(chat), str(mid), json.dumps(files)),
                )

    def cache_external_message(self, mid, chat, speaker, text, *, ts=0, uid="", files=None):
        """Cache a NapCat get_msg-resolved message isolated by (chat, mid) and marked is_backfilled=1."""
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

    def last_other_utterance(self, chat, exclude_uid, exclude_mid, *, target_ts=None, max_age=300):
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
        if speaker == NAME or not uid or (exclude_uid and uid == str(exclude_uid)):
            return None
        if bound_ts - int(ts) > max_age:
            return None
        return mid, speaker, text, uid

    def parent_with_uid(self, chat, mid):
        with self._lock:
            return self.db.execute(
                "SELECT mid, speaker, text, uid FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                (str(chat), str(mid)),
            ).fetchone()

    def parent(self, chat, mid):
        with self._lock:
            return self.db.execute(
                "SELECT mid, speaker, text FROM messages WHERE chat=? AND mid=? AND reaction_to IS NULL",
                (str(chat), str(mid)),
            ).fetchone()

    def media_for(self, chat, target, quote, question):
        base = "SELECT m.mid, f.refs FROM messages m JOIN media f ON m.chat=f.chat AND m.mid=f.mid WHERE m.chat=? AND "
        with self._lock:
            for mid in (target, quote):
                if mid:
                    hit = self.db.execute(base + "m.mid=?", (str(chat), str(mid))).fetchone()
                    if hit:
                        return hit[0], json.loads(hit[1])
            if not quote and IMAGE_ASK.search(question):
                now = int(time.time())
                hit = self.db.execute(
                    base
                    + "m.is_backfilled=0 AND m.ts>=? AND m.rowid < (SELECT rowid FROM messages WHERE chat=? AND mid=?) "
                    "ORDER BY m.ts DESC, m.rowid DESC LIMIT 1",
                    (str(chat), now - 300, str(chat), str(target)),
                ).fetchone()
                if hit:
                    return hit[0], json.loads(hit[1])
        return None

    def answered(self, chat, mid):
        with self._lock:
            return (
                self.db.execute(
                    "SELECT 1 FROM messages WHERE chat=? AND mid=? AND answered=1",
                    (str(chat), str(mid)),
                ).fetchone()
                is not None
            )

    def mark_answered(self, chat, trigger, target=None):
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
        chat,
        through=None,
        *,
        group=False,
        limit=CONTEXT_LIMIT,
        min_keep=ACTIVE_CONTEXT_MIN,
        window_secs=ACTIVE_CONTEXT_GAP,
    ):
        """Return dynamic active-session context (12..36 msgs) with `through` pinned deterministically at rows[-1]."""
        target_row = None
        target_rowid = None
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
                             AND (ts <= ? OR (ts = ? AND rowid < ?)) AND rowid <= ?
                           ORDER BY ts DESC, rowid DESC LIMIT ?""",
                        (str(chat), str(through), t_ts, t_ts, target_rowid, target_rowid, bg_limit),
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
                    if not LINK.search(r[2]) and not (r[1] == NAME and LINK_TOPIC.search(r[2]))
                ]
            elif len(raw_bg) > 1:
                raw_bg = [
                    r
                    for r in raw_bg[:-1]
                    if not LINK.search(r[2]) and not (r[1] == NAME and LINK_TOPIC.search(r[2]))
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

    def timing(self, chat, rows):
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

    def can_interject(self, chat, now, continuing=False, interval=180, quiet_hours=None):
        if interval <= 0:
            return False
        d = datetime.fromtimestamp(now, TZ)
        if not in_active_hours(d.hour, quiet_hours):
            return False
        if continuing:
            return True
        with self._lock:
            return not self.db.execute(
                "SELECT 1 FROM messages WHERE chat=? AND proactive=1 AND ts>? AND reaction_to IS NULL LIMIT 1",
                (str(chat), now - interval),
            ).fetchone()


@dataclass
class Room:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    arrival_seq: int = 0
    latest_direct_arrival: int = 0
    latest_stop_arrival: int = 0
    generation: int = 0
    handled_generation: int = -1
    stop_seq: int = 0
    direct_seq: int = 0
    active_direct: int = 0
    last_direct_ts: float = 0.0
    proactive_cancellable: set[asyncio.Task] = field(default_factory=set)
    through: str | None = None
    quote: tuple[str, tuple[str, str, str]] | None = None
    mute_until: float = 0.0
    last_sent: float = 0.0
    proactive_sent: list[float] = field(default_factory=list)

    def clear_proactive(self):
        self.through = None
        self.quote = None

    def cancel_proactive(self):
        """Cancel all cancellable proactive tasks (sleep/retrieval/LLM), never mid-send bookkeeping."""
        self.generation += 1
        self.clear_proactive()
        for t in list(self.proactive_cancellable):
            if not t.done():
                t.cancel()
        self.proactive_cancellable.clear()

    def has_space(self, now, count=1):
        self.proactive_sent[:] = [t for t in self.proactive_sent if t > now - WINDOW_SECONDS]
        return len(self.proactive_sent) + count <= MAX_PER_KIND


class Bot:
    def __init__(self, store, engine, send, owner, self_id, name="机器人"):
        self.name = name
        self.store, self.engine, self.send = store, engine, send
        self.owner = str(owner) if owner else None
        self.self_id = str(self_id or "")
        self.rooms = defaultdict(Room)
        self.jobs = set()
        self.bg_jobs = set()
        self.vision = None
        self.panel = None
        self.pending_replies = set()

    def _track(self, coro, *, background=False):
        task = asyncio.create_task(coro)
        bucket = self.bg_jobs if background else self.jobs
        bucket.add(task)
        task.add_done_callback(bucket.discard)
        return task

    async def _cache_owner_stickers(self, mid, files):
        if not self.panel or not hasattr(self.send, "download"):
            return
        now = int(time.time())
        for kind, ref in files:
            try:
                raw = await self.send.download(mid, kind, ref)
                if not raw:
                    continue
                asset_id, filename = await asyncio.to_thread(
                    save_sticker_bytes, self.panel.folder, raw
                )
                await asyncio.to_thread(self.panel.add_asset, asset_id, ref, str(mid), now, filename)
            except Exception as exc:
                print("sticker cache failed:", type(exc).__name__)

    async def _resolve_unknown_parent(self, chat, reply_id, *, private=False):
        if not reply_id or not hasattr(self.send, "lookup_message"):
            return None
        try:
            info = await asyncio.wait_for(
                self.send.lookup_message(
                    chat,
                    reply_id,
                    self_id=self.self_id,
                    bot_name=self.name,
                    owner=self.owner,
                ),
                timeout=3.0,
            )
        except Exception:
            return None
        if not info or not info.get("text"):
            return None
        # Re-check whitelist BEFORE persisting any backfilled message locally.
        if not private and self.panel:
            snap = await asyncio.to_thread(self.panel.snapshot, chat)
            if not snap.get("enabled"):
                return None
        await asyncio.to_thread(
            self.store.cache_external_message,
            info["mid"],
            chat,
            info["speaker"],
            info["text"],
            ts=info.get("ts") or 0,
            uid=info.get("uid") or "",
            files=info.get("files") or None,
        )
        return info

    async def _resolve_and_dispatch(
        self, chat_type, chat_id, chat, room, mid, text, reply_id, arrival_seq
    ):
        """Single resolution & dispatch path for an unseen quoted parent with pure arrival_seq ordering."""
        private = chat_type == "private"
        info = await self._resolve_unknown_parent(chat, reply_id, private=private)
        if arrival_seq <= room.latest_stop_arrival or room.mute_until > time.time():
            return
        if self.panel:
            snap = await asyncio.to_thread(self.panel.snapshot, chat)
            if (not private and not snap.get("enabled")) or not snap.get("live_reply", False):
                return
        else:
            snap = None

        parent = (info["mid"], info["speaker"], info["text"]) if info else None
        is_direct_quote = bool(info and self.self_id and info.get("uid") == self.self_id)
        if is_direct_quote:
            if not private and STOP_TURN.match(text.replace(self.name, "").strip()):
                if arrival_seq > max(room.latest_stop_arrival, room.latest_direct_arrival):
                    room.latest_stop_arrival = arrival_seq
                    room.latest_direct_arrival = max(room.latest_direct_arrival, arrival_seq)
                    room.stop_seq += 1
                    room.direct_seq += 1
                    room.cancel_proactive()
                return
            # Pure arrival monotonicity: newer direct quote always supersedes older one; older never preempts newer.
            if arrival_seq <= room.latest_direct_arrival:
                return
            room.latest_direct_arrival = arrival_seq
            room.direct_seq += 1
            room.last_direct_ts = time.time()
            room.cancel_proactive()
            self._track(
                self._respond_direct(
                    chat_type,
                    chat_id,
                    chat,
                    room,
                    mid,
                    (mid, parent),
                    None,
                    room.stop_seq,
                    room.direct_seq,
                    DIRECT_DELAY,
                )
            )
            return

        # A late non-direct backfill must NEVER overwrite a newer message's proactive slot.
        if arrival_seq < room.arrival_seq or arrival_seq <= room.latest_direct_arrival:
            return
        if snap and snap.get("proactive_interval", 180) <= 0:
            return
        self._schedule_proactive(
            chat_type, chat_id, chat, room, mid, (mid, parent) if parent else None
        )

    def _schedule_proactive(self, chat_type, chat_id, chat, room, mid, quote):
        room.through = mid
        room.quote = quote
        room.generation += 1
        gen = room.generation
        dseq = room.direct_seq
        sseq = room.stop_seq
        self._track(
            self._respond_proactive(chat_type, chat_id, chat, room, gen, sseq, dseq, GROUP_PAUSE)
        )

    def receive(self, event):
        if event.get("post_type") != "message":
            return
        # Strict event-level account isolation: when self_id is bound, require matching event self_id.
        event_self = str(event.get("self_id") or "")
        if self.self_id and event_self != self.self_id:
            return

        msg_type = event.get("message_type")
        uid = str(event.get("user_id") or "")
        mid = str(event.get("message_id") or "")
        if not uid or not mid:
            return
        if self.self_id and uid == self.self_id:
            return

        private = msg_type == "private"
        if private:
            if not self.owner or uid != self.owner:
                return
            chat = "private:" + uid
            raw_chat_id = uid
        elif msg_type == "group":
            raw_chat_id = str(event.get("group_id") or "")
            if not raw_chat_id:
                return
            chat = raw_chat_id
        else:
            return

        msg_time = event.get("time")
        if isinstance(msg_time, (int, float)) and msg_time > 0 and time.time() - msg_time > 300:
            return

        parsed = parse_onebot_message(
            event.get("message") if event.get("message") is not None else event.get("raw_message"),
            self_id=self.self_id,
            bot_name=self.name,
        )
        text = parsed.text
        if not text:
            return

        cfg = None
        if self.panel:
            if not private:
                group_name = event.get("group_name")
                if self.panel.needs_room_write(chat, group_name):
                    self._track(asyncio.to_thread(self.panel.seen, chat, group_name), background=True)
            cfg = self.panel.snapshot(chat)
            if not private and not cfg.get("enabled"):
                return

        if private and parsed.files and uid == self.owner:
            self._track(self._cache_owner_stickers(mid, parsed.files))

        address = LINK.sub(" ", text)
        shared_link = address != text
        named = bool(self.name) and self.name.casefold() in address.casefold()
        parent = self.store.parent(chat, parsed.reply_id) if parsed.reply_id else None
        direct = private or named or parsed.mentioned_me or (parent is not None and parent[1] == NAME)

        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        if self.owner and uid == self.owner:
            speaker = OWNER_SPEAKER
        else:
            nick = str(sender.get("card") or sender.get("nickname") or "").strip()[:16]
            if not nick or nick in (NAME, OWNER_SPEAKER) or nick.startswith((NAME, OWNER_SPEAKER)):
                speaker = "群友" + uid[-4:]
            else:
                speaker = nick

        msg_ts = int(msg_time) if isinstance(msg_time, (int, float)) and msg_time > 0 else None
        if not self.store.add(mid, chat, speaker, text, ts=msg_ts, uid=uid):
            return
        if parsed.files:
            self.store.add_media(chat, mid, parsed.files)

        room = self.rooms[chat]
        room.arrival_seq += 1
        my_arrival = room.arrival_seq

        is_mute_cmd = bool(
            re.fullmatch(
                re.escape(self.name)
                + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
                text,
            )
        )
        is_stop_cmd = bool(
            not private and direct and STOP_TURN.match(text.replace(self.name, "").strip())
        )
        is_bare_at = bool(self.name and text.strip().casefold() == self.name.casefold())

        # Auto-collect plain text utterances (excluding media, bare @bot, mute & stop commands).
        if (
            not private
            and cfg
            and cfg.get("auto_collect_enabled")
            and uid in cfg.get("auto_collect_targets", ())
            and not parsed.has_media
            and not parsed.files
            and not parsed.is_card_share
            and not is_mute_cmd
            and not is_stop_cmd
            and not is_bare_at
        ):
            clean_rep = clean_text(_retrieval_query(text, self.name))
            if clean_rep and _is_usable_message(clean_rep):
                trigger = ""
                if parsed.reply_id:
                    p_row = self.store.parent_with_uid(chat, parsed.reply_id)
                    if (
                        p_row
                        and p_row[1] != NAME
                        and p_row[3]
                        and p_row[3] != uid
                        and _is_usable_message(clean_text(p_row[2]))
                    ):
                        trigger = clean_text(p_row[2])[:220]
                if not trigger:
                    prev_row = self.store.last_other_utterance(chat, uid, mid, target_ts=msg_ts)
                    if prev_row and _is_usable_message(clean_text(prev_row[2])):
                        trigger = clean_text(prev_row[2])[:220]
                g_name = event.get("group_name") or (
                    self.panel._known_rooms.get(chat) if self.panel else chat
                )

                def _safe_collect():
                    try:
                        self.panel.collect_live_utterance(
                            chat, g_name, trigger, clean_rep, uid, msg_ts
                        )
                    except Exception as exc:
                        print("auto_collect skipped:", type(exc).__name__)

                self._track(asyncio.to_thread(_safe_collect), background=True)

        command = re.fullmatch(
            re.escape(self.name)
            + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
            text,
        )
        if command and self.owner and uid == self.owner:
            word, n, unit = command.groups()
            room.mute_until = (
                time.time() + int(n or 2) * (60 if unit == "m" else 3600)
                if word in ("闭嘴", "静音")
                else 0
            )
            room.latest_stop_arrival = my_arrival
            room.latest_direct_arrival = max(room.latest_direct_arrival, my_arrival)
            room.stop_seq += 1
            room.direct_seq += 1
            room.cancel_proactive()
            if word != "说话":
                return

        if is_stop_cmd:
            room.latest_stop_arrival = my_arrival
            room.latest_direct_arrival = max(room.latest_direct_arrival, my_arrival)
            room.stop_seq += 1
            room.direct_seq += 1
            room.cancel_proactive()
            return

        plain_share = (shared_link or parsed.is_card_share) and not (named or parsed.mentioned_me)
        if not private and (parsed.other_mention or plain_share):
            if not direct:
                room.cancel_proactive()
            return

        if cfg and not cfg.get("live_reply", False):
            return
        if room.mute_until > time.time():
            return

        chat_type = "private" if private else "group"
        quote = (mid, parent) if parent else None
        unknown_parent = parsed.reply_id if (parsed.reply_id and not parent) else None

        if direct:
            room.latest_direct_arrival = my_arrival
            room.direct_seq += 1
            room.last_direct_ts = time.time()
            room.cancel_proactive()
            self._track(
                self._respond_direct(
                    chat_type,
                    raw_chat_id,
                    chat,
                    room,
                    mid,
                    quote,
                    unknown_parent,
                    room.stop_seq,
                    room.direct_seq,
                    DIRECT_DELAY,
                )
            )
            return

        if unknown_parent and hasattr(self.send, "lookup_message"):
            self._track(
                self._resolve_and_dispatch(
                    chat_type,
                    raw_chat_id,
                    chat,
                    room,
                    mid,
                    text,
                    unknown_parent,
                    my_arrival,
                )
            )
            return

        if cfg and cfg.get("proactive_interval", 180) <= 0:
            return
        self._schedule_proactive(chat_type, raw_chat_id, chat, room, mid, quote)

    async def _respond_direct(
        self, chat_type, chat_id, chat, room, target, quote, unknown_parent, stop_seq, direct_seq, delay
    ):
        room.active_direct += 1
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            async with room.lock:
                await self._execute_turn(
                    chat_type,
                    chat_id,
                    chat,
                    room,
                    direct=True,
                    target=target,
                    quote=quote,
                    unknown_parent=unknown_parent,
                    stop_seq=stop_seq,
                    direct_seq=direct_seq,
                    generation=None,
                )
        finally:
            room.active_direct = max(0, room.active_direct - 1)

    async def _respond_proactive(
        self, chat_type, chat_id, chat, room, generation, stop_seq, direct_seq, delay
    ):
        cur_task = asyncio.current_task()
        scheduled_at = time.time()
        if cur_task is not None:
            room.proactive_cancellable.add(cur_task)
        try:
            await asyncio.sleep(delay)
            async with room.lock:
                if (
                    generation != room.generation
                    or room.handled_generation == generation
                    or room.direct_seq != direct_seq
                    or room.stop_seq != stop_seq
                ):
                    return
                if room.active_direct > 0 or room.last_direct_ts >= scheduled_at:
                    return
                room.handled_generation = generation
                target, quote = room.through, room.quote
                await self._execute_turn(
                    chat_type,
                    chat_id,
                    chat,
                    room,
                    direct=False,
                    target=target,
                    quote=quote,
                    unknown_parent=None,
                    stop_seq=stop_seq,
                    direct_seq=direct_seq,
                    generation=generation,
                )
        except asyncio.CancelledError:
            pass
        finally:
            if cur_task is not None:
                room.proactive_cancellable.discard(cur_task)

    async def _execute_turn(
        self,
        chat_type,
        chat_id,
        chat,
        room,
        *,
        direct,
        target,
        quote,
        unknown_parent,
        stop_seq,
        direct_seq,
        generation,
    ):
        private = chat_type == "private"
        cur_task = asyncio.current_task()
        reserved = set()

        def _sync_ok(t, *, continuing=False):
            if room.stop_seq != stop_seq or t < room.mute_until:
                return False
            if room.direct_seq != direct_seq:
                return False
            if not direct and not continuing and generation != room.generation:
                return False
            return True

        async def ready(now, *, continuing=False, action=None):
            if not _sync_ok(now, continuing=continuing):
                return None
            snap = None
            if self.panel:
                snap = await asyncio.to_thread(self.panel.snapshot, chat)
                if (not private and not snap.get("enabled")) or not snap.get("live_reply", False):
                    return None
                if not direct and not continuing and snap.get("proactive_interval", 180) <= 0:
                    return None
                if action and action.get("action") == "sticker":
                    if not snap.get("stickers_enabled") or action["id"] not in snap.get("labels", {}):
                        return None
                    if hasattr(self.send, "stickers"):
                        self.send.stickers = dict(snap.get("keys") or {})
                # Re-check sequence counters AFTER the threadpool await.
                if not _sync_ok(time.time(), continuing=continuing):
                    return None
            return snap or {}

        def record(outcome):
            print("group decision", datetime.now(TZ).strftime("%H:%M:%S"), str(chat)[-6:], outcome)

        try:
            now = time.time()
            config = await ready(now)
            if config is None:
                return
            if target and await asyncio.to_thread(self.store.answered, chat, target):
                return
            if not self.panel:
                config = None
            interval = config.get("proactive_interval", 180) if config else 180
            quiet_hours = config.get("quiet_hours") if config else None
            if config and hasattr(self.send, "stickers"):
                self.send.stickers = dict(config.get("keys") or {})

            options = None
            if not direct:
                if not room.has_space(now):
                    record("window_full")
                    return
                if not await asyncio.to_thread(
                    self.store.can_interject, chat, now, False, interval, quiet_hours
                ):
                    record(
                        "quiet_hours"
                        if not in_active_hours(datetime.fromtimestamp(now, TZ).hour, quiet_hours)
                        else "cooldown"
                    )
                    return
                options = {"reply"}

            if unknown_parent and quote is None:
                info = await self._resolve_unknown_parent(chat, unknown_parent, private=private)
                if info:
                    quote = (target, (info["mid"], info["speaker"], info["text"]))
                if await ready(time.time()) is None:
                    return

            rows = await asyncio.to_thread(self.store.recent, chat, target, group=not private)
            if not rows or (target and rows[-1][0] != str(target)):
                return
            quoted_message = (quote[1][1], quote[1][2]) if quote else None
            timing = await asyncio.to_thread(self.store.timing, chat, rows)

            link_request = (
                not private
                and direct
                and (
                    LINK.search(rows[-1][2])
                    or LINK_TOPIC.search(rows[-1][2])
                    or (quote and LINK.search(quote[1][2]))
                )
            )
            visual = None
            if self.vision and self.engine.vision and not link_request:
                quote_id = quote[1][0] if quote else unknown_parent
                ref = await asyncio.to_thread(
                    self.store.media_for, chat, target, quote_id, rows[-1][2]
                )
                if not ref and unknown_parent and direct and not re.search(r"发.{0,5}表情包", rows[-1][2]):
                    ref = (unknown_parent, [])
                if ref:
                    image_mid, files = ref
                    try:
                        visual = await self.vision.describe(
                            chat, image_mid, files, lambda: _sync_ok(time.time())
                        )
                    except TimeoutError:
                        print("vision timeout")
                    if await ready(time.time()) is None:
                        return
                    if not visual and not direct and image_mid == target:
                        record("media_unavailable")
                        return

            corpus_hits = []
            if self.panel and (direct or (options and "reply" in options)):
                corpus_hits, _ = await search_corpus_for_rows(
                    self.panel,
                    rows,
                    self.engine,
                    direct,
                    config,
                    chat,
                    exclude_current=True,
                    quoted_message=quoted_message,
                    visual=visual,
                    timing=timing,
                )
                if await ready(time.time()) is None:
                    return

            action = await self.engine.decide(
                rows,
                direct,
                private=private,
                options=options,
                timing=timing,
                quoted_message=quoted_message,
                corpus_hits=corpus_hits,
                **({"config": config} if config else {}),
                **({"visual": visual} if visual else {}),
            )
            if await ready(time.time(), action=action) is None:
                return
            if corpus_hits:
                print(
                    "selection",
                    "context",
                    len(rows),
                    "candidates",
                    len(corpus_hits),
                    "via",
                    action.get("via", "unknown"),
                    "action",
                    action["action"],
                )
            if action["action"] == "silent":
                record("silent")
                return
            if target and await asyncio.to_thread(self.store.answered, chat, target):
                return

            bubbles = action.get("bubbles", [None])
            if self.panel and action.get("bubbles"):
                keys = set(bubbles) | {"\n".join(bubbles)}
                if keys & self.pending_replies:
                    return
                self.pending_replies.update(keys)
                reserved = keys
                if await asyncio.to_thread(lambda: any(self.panel.reply_cooling(k) for k in keys)):
                    return

            for i, line in enumerate(bubbles):
                if i:
                    if not direct and cur_task is not None:
                        room.proactive_cancellable.add(cur_task)
                    await asyncio.sleep(0.85)
                now = time.time()
                if not direct:
                    if not room.has_space(now, len(bubbles) - i) or not await asyncio.to_thread(
                        self.store.can_interject, chat, now, i > 0, interval, quiet_hours
                    ):
                        return
                # Final fresh policy/sequence gate with ZERO awaits before self.send().
                fresh_cfg = await ready(time.time(), continuing=i > 0, action=action)
                if fresh_cfg is None:
                    return
                if not direct:
                    cur_qh = fresh_cfg.get("quiet_hours", quiet_hours) if fresh_cfg else quiet_hours
                    if not in_active_hours(datetime.fromtimestamp(time.time(), TZ).hour, cur_qh):
                        return
                outgoing = action
                if (
                    i == 0
                    and not private
                    and target
                    and action["action"] == "reply"
                    and (direct or len(bubbles) > 1)
                ):
                    outgoing = {
                        "action": "quote_reply",
                        "target": target,
                        "bubbles": action["bubbles"],
                    }

                # Enter non-cancellable atomic send + bookkeeping phase so a sent bubble is never lost.
                if not direct and cur_task is not None:
                    room.proactive_cancellable.discard(cur_task)

                mid = await self.send(chat_type, chat_id, outgoing, line, i)
                labels_map = (fresh_cfg or config or {}).get("labels") or {}
                saved = (
                    sticker_text(outgoing["id"], labels_map)
                    if outgoing["action"] == "sticker"
                    else line or ""
                )
                if i == 0:
                    self.store.mark_answered(chat, target)
                self.store.add(mid, chat, NAME, saved, proactive=(not direct and i == 0))
                room.last_sent = time.time()
                if not direct:
                    room.proactive_sent.append(room.last_sent)
                if self.panel and action.get("bubbles") and line:
                    try:
                        await asyncio.to_thread(self.panel.record_corpus_usage, chat, line)
                    except Exception as exc:
                        print("record_corpus_usage skipped:", type(exc).__name__)
                print(
                    "sent",
                    action.get("source") or outgoing["action"],
                    "direct" if direct else "proactive",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print("response failed:", type(exc).__name__)
        finally:
            if not direct and cur_task is not None:
                room.proactive_cancellable.discard(cur_task)
            self.pending_replies.difference_update(reserved)
            if not direct and generation == room.generation:
                room.clear_proactive()
