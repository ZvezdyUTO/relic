"""Core QQ conversation store, room state machine, cooldowns, and response scheduler."""

import asyncio
import json
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from engine import BOT_SPEAKER, CONTEXT_LIMIT, EMOJI, OWNER_SPEAKER
from importer import _is_usable_message, clean_text
from media import IMAGE_ASK, save_sticker_bytes, sticker_text
from onebot import parse_emoji_like_notice, parse_onebot_message
from panel_store import digest
from retrieval import CANDIDATE_LIMIT, COOLDOWN, diversify_candidates, hybrid_recall, vector_model_key

TZ = ZoneInfo("Asia/Shanghai")
NAME = BOT_SPEAKER
GROUP_PAUSE = 3.5
PROACTIVE_INTERVAL = {"reply": 180}
WINDOW_SECONDS = 300
MAX_PER_KIND = 8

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
    """Strip synthetic reply/reaction annotations and leading bot addressing for accurate lookup."""
    s = re.sub(r"^\[回复 m\d+\]\s*", "", (text or "").strip())
    s = re.sub(r"\s*\[机器人已点[^\]]+\]$", "", s).strip()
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
    panel, rows, engine, direct, config, chat, top_k=CANDIDATE_LIMIT, *, exclude_current=False
):
    """Shared retrieval and quote cooldown for one live or simulated turn."""
    meta = dict(
        queries=[], mood="", routes=dict(lexical=0, vector=0, exploration=0),
        context_count=min(len(rows), CONTEXT_LIMIT), candidate_count=0,
        route_count=0, recalled=0, cooldown_filtered=0, fresh_count=0,
    )
    if not panel or not rows or not panel.has_corpus():
        return [], meta
    query = _retrieval_query(rows[-1][2], engine.name)
    previous = _retrieval_query(rows[-2][2], engine.name) if len(rows) > 1 else ""
    plan = await engine.plan_retrieval(rows, direct, config)
    meta.update(plan)
    for k in ("reply_intent", "mood"):
        if plan.get(k):
            config[k] = plan[k]
    client, model = engine.embedding_provider()
    base_url = engine.embedding_base_url() if hasattr(engine, "embedding_base_url") else ""
    vkey = vector_model_key(base_url, model) if model else ""
    usage = await asyncio.to_thread(panel.get_usage_map, chat)
    pool = await hybrid_recall(panel, query, **plan, previous=previous, usage=usage,
                               client=client, embedding_model=model, vector_key=vkey, meta=meta)
    now = time.time()
    # Quotes imported alongside the corpus must not bypass the bot-wide cooldown.
    cooling = {key for key, info in usage.items() if now - info["last_used_ts"] < COOLDOWN}
    if cooling:
        config["cooling"] = cooling
        config["quotes"] = {k: v for k, v in config["quotes"].items() if digest("\n".join(v)) not in cooling}
    recent = [t for _, who, t in rows[-8:] if who == BOT_SPEAKER]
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
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS messages(
              mid TEXT PRIMARY KEY,
              chat TEXT,
              speaker TEXT,
              text TEXT,
              ts INTEGER,
              proactive INTEGER DEFAULT 0,
              reaction_to TEXT,
              answered INTEGER NOT NULL DEFAULT 0,
              uid TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS media(mid TEXT PRIMARY KEY, refs TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS recent ON messages(chat, ts);
        """
        )
        if not any(col[1] == "uid" for col in self.db.execute("PRAGMA table_info(messages)")):
            self.db.execute("ALTER TABLE messages ADD COLUMN uid TEXT DEFAULT ''")
        self.prune()

    def prune(self):
        self.db.execute("DELETE FROM messages WHERE ts < ?", (time.time() - 14 * 86400,))
        self.db.execute("DELETE FROM media WHERE mid NOT IN (SELECT mid FROM messages)")
        self.next_prune = time.time() + 86400

    def add(self, mid, chat, speaker, text, proactive=False, reaction_to=None, ts=None, uid=""):
        if time.time() > self.next_prune:
            self.prune()
        stamp = int(ts) if ts is not None else int(time.time())
        return self.db.execute(
            "INSERT OR IGNORE INTO messages(mid,chat,speaker,text,ts,proactive,reaction_to,uid) VALUES (?,?,?,?,?,?,?,?)",
            (str(mid), str(chat), speaker, text, stamp, int(bool(proactive)), reaction_to, str(uid or "")),
        ).rowcount

    def last_other_utterance(self, chat, exclude_uid, exclude_mid, max_age=300):
        """Return the immediately preceding group message only if its trusted UID is another non-bot user."""
        row = self.db.execute(
            """SELECT mid, speaker, text, ts, uid FROM messages
               WHERE chat=? AND reaction_to IS NULL AND mid != ?
               ORDER BY rowid DESC LIMIT 1""",
            (str(chat), str(exclude_mid)),
        ).fetchone()
        if not row:
            return None
        mid, speaker, text, ts, uid = row
        if speaker == NAME or not uid or (exclude_uid and uid == str(exclude_uid)):
            return None
        if int(time.time()) - int(ts) > max_age:
            return None
        return mid, speaker, text, uid

    def parent_with_uid(self, chat, mid):
        return self.db.execute(
            "SELECT mid, speaker, text, uid FROM messages WHERE mid=? AND chat=? AND reaction_to IS NULL AND ts>=?",
            (str(mid), chat, int(time.time()) - 14 * 86400),
        ).fetchone()

    def media_for(self, chat, target, quote, question):
        base = (
            "SELECT m.mid, f.refs FROM messages m JOIN media f ON m.mid=f.mid "
            "WHERE m.chat=? AND m.ts>=? AND "
        )
        now = int(time.time())
        for mid in (target, quote):
            if mid:
                hit = self.db.execute(base + "m.mid=?", (chat, now - 14 * 86400, str(mid))).fetchone()
                if hit:
                    return hit[0], json.loads(hit[1])
        if not quote and IMAGE_ASK.search(question):
            hit = self.db.execute(
                base
                + "m.rowid < (SELECT rowid FROM messages WHERE mid=? AND chat=?) "
                "ORDER BY m.rowid DESC LIMIT 1",
                (chat, now - 120, str(target), chat),
            ).fetchone()
            if hit:
                return hit[0], json.loads(hit[1])
        return None

    def reaction_target(self, mid):
        return self.db.execute(
            "SELECT chat, text FROM messages WHERE mid=? AND speaker != ? AND speaker != ? "
            "AND reaction_to IS NULL AND ts>=?",
            (str(mid), NAME, OWNER_SPEAKER, int(time.time()) - 14 * 86400),
        ).fetchone()

    def answered(self, chat, mid):
        return (
            self.db.execute(
                "SELECT 1 FROM messages WHERE chat=? AND mid=? AND answered=1", (chat, str(mid))
            ).fetchone()
            is not None
        )

    def mark_answered(self, chat, trigger, target):
        ids = [str(x) for x in (trigger, target) if x]
        if not ids:
            return
        self.db.execute(
            "UPDATE messages SET answered=1 WHERE chat=? AND mid IN (" + ",".join("?" for _ in ids) + ")",
            [chat, *ids],
        )

    def parent(self, chat, mid):
        return self.db.execute(
            "SELECT mid, speaker, text FROM messages WHERE mid=? AND chat=? AND reaction_to IS NULL AND ts>=?",
            (str(mid), chat, int(time.time()) - 14 * 86400),
        ).fetchone()

    def recent(self, chat, quote=None, through=None, *, group=False, pin=None):
        cutoff = ""
        params = [chat, int(time.time()) - 14 * 86400]
        if through:
            cutoff = "AND rowid <= (SELECT rowid FROM messages WHERE chat=? AND mid=?) "
            params.extend([chat, str(through)])
        rows = self.db.execute(
            "SELECT mid, speaker, text FROM messages WHERE chat=? AND reaction_to IS NULL AND ts>=? "
            + cutoff
            + "ORDER BY ts DESC, rowid DESC LIMIT ?",
            [*params, CONTEXT_LIMIT],
        ).fetchall()[::-1]
        if group and rows:
            candidates = rows if pin else rows[:-1]
            rows = [
                r
                for r in candidates
                if not LINK.search(r[2]) and not (r[1] == NAME and LINK_TOPIC.search(r[2]))
            ] + ([] if pin else rows[-1:])
        if pin and not any(mid == str(pin) for mid, _, _ in rows):
            original = self.parent(chat, pin)
            if original:
                rows = [original] + rows[-(CONTEXT_LIMIT - 1):]
        if quote:
            child_id, parent = quote
            if not any(r[0] == parent[0] for r in rows):
                rows = [parent] + rows[-(CONTEXT_LIMIT - 1):]
            ref = next(i for i, r in enumerate(rows, 1) if r[0] == parent[0])
            rows = [
                (mid, who, f"[回复 m{ref}] {text}" if mid == str(child_id) else text)
                for mid, who, text in rows
            ]
        reactions = dict(
            self.db.execute(
                "SELECT reaction_to, text FROM messages WHERE chat=? AND reaction_to IS NOT NULL AND ts>=? "
                "ORDER BY ts, rowid",
                (chat, int(time.time()) - 14 * 86400),
            )
        )
        return [
            (mid, who, text + (f" [机器人已点{reactions[mid]}]" if mid in reactions else ""))
            for mid, who, text in rows
        ]

    def timing(self, chat, rows):
        now = int(time.time())
        if not rows:
            return None
        ids = [mid for mid, _, _ in rows]
        stamps = self.db.execute(
            "SELECT mid, ts FROM messages WHERE chat=? AND mid IN (" + ",".join("?" for _ in ids) + ")",
            [chat, *ids],
        )
        ages = {mid: max(0, now - ts) for mid, ts in stamps}
        last = self.db.execute(
            "SELECT max(ts) FROM messages WHERE chat=? AND proactive=1", (chat,)
        ).fetchone()[0]
        return ages, max(0, now - last) if last is not None else None

    def can_interject(
        self, chat, now, continuing=False, kind="reply", intervals=None, quiet_hours=None
    ):
        d = datetime.fromtimestamp(now, TZ)
        if not in_active_hours(d.hour, quiet_hours):
            return False
        if continuing:
            return True
        return not self.db.execute(
            "SELECT 1 FROM messages WHERE chat=? AND proactive=1 AND ts>? "
            "AND (reaction_to IS NOT NULL)=? LIMIT 1",
            (chat, now - (intervals or PROACTIVE_INTERVAL)[kind], int(kind == "react")),
        ).fetchone()


@dataclass
class Room:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    handled_generation: int = -1
    interrupt: int = 0
    direct: bool = False
    caller: str | None = None
    through: str | None = None
    quote: tuple[str, tuple[str, str, str]] | None = None
    follow: str | None = None
    unknown_parent: str | None = None
    mute_until: float = 0
    last_sent: float = 0
    proactive_sent: dict[str, list[float]] = field(
        default_factory=lambda: {"reply": [], "react": []}
    )

    def clear_turn(self):
        self.direct = False
        self.caller = self.through = self.quote = self.follow = self.unknown_parent = None

    def has_space(self, kind, now, count=1):
        times = self.proactive_sent[kind]
        times[:] = [t for t in times if t > now - WINDOW_SECONDS]
        return len(times) + count <= MAX_PER_KIND


class Bot:
    def __init__(self, store, engine, send, owner, self_id, groups=None, name="机器人"):
        self.name = name
        self.store, self.engine, self.send = store, engine, send
        self.owner = str(owner) if owner else None
        self.self_id = str(self_id or "")
        self.groups = set(groups or {"*"})
        self.rooms = defaultdict(Room)
        self.jobs = set()
        self.bg_jobs = set()
        self.reaction_times = {}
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
                self.panel.add_asset(asset_id, ref, str(mid), now, filename)
            except Exception as exc:
                print("sticker cache failed:", type(exc).__name__)

    def handle_notice(self, event):
        # Emoji-like reactions are disabled so turns are never spent on reactions.
        return

    def receive(self, event):
        if event.get("post_type") != "message":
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
            if uid != self.owner:
                return
            chat = "private:" + uid
            raw_chat_id = uid
        elif msg_type == "group":
            raw_chat_id = str(event.get("group_id") or "")
            if not raw_chat_id or ("*" not in self.groups and raw_chat_id not in self.groups):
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
        if not text or text.startswith("绑定后台"):
            return

        cfg = None
        if not private and self.panel:
            group_name = event.get("group_name")
            if self.panel.needs_room_write(chat, group_name):
                self._track(asyncio.to_thread(self.panel.seen, chat, group_name), background=True)
            cfg = self.panel.snapshot(chat)
            if cfg.get("disabled"):
                return

        # Cache owner's private images/stickers for the sticker bank.
        if private and parsed.files and uid == self.owner:
            self._track(self._cache_owner_stickers(mid, parsed.files))

        address = LINK.sub(" ", text)
        shared_link = address != text
        named = bool(self.name) and self.name.casefold() in address.casefold()
        parent = self.store.parent(chat, parsed.reply_id) if parsed.reply_id else None
        direct = private or named or parsed.mentioned_me or (parent is not None and parent[1] == NAME)

        sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        if uid == self.owner:
            speaker = OWNER_SPEAKER
        else:
            nick = str(sender.get("card") or sender.get("nickname") or "").strip()[:16]
            if not nick or nick in (NAME, OWNER_SPEAKER) or nick.startswith((NAME, OWNER_SPEAKER)):
                speaker = "群友" + uid[-4:]
            else:
                speaker = nick

        if not self.store.add(mid, chat, speaker, text, uid=uid):
            return
        if parsed.files:
            self.store.db.execute(
                "INSERT OR IGNORE INTO media(mid, refs) VALUES (?, ?)",
                (mid, json.dumps(parsed.files)),
            )

        # Auto-collect plain text utterances (strictly excluding images/media/cards/links)
        # from configured target QQ accounts into the permanent corpus database.
        if (
            not private
            and cfg
            and cfg.get("auto_collect_enabled")
            and uid in cfg.get("auto_collect_targets", ())
            and not parsed.has_media
            and not parsed.files
            and not parsed.is_card_share
        ):
            clean_rep = clean_text(_retrieval_query(text, self.name))
            is_mute_cmd = bool(
                re.fullmatch(
                    re.escape(self.name)
                    + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
                    text,
                )
            )
            if clean_rep and not is_mute_cmd and _is_usable_message(clean_rep):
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
                    prev_row = self.store.last_other_utterance(chat, uid, mid)
                    if prev_row and _is_usable_message(clean_text(prev_row[2])):
                        trigger = clean_text(prev_row[2])[:220]
                g_name = event.get("group_name") or (
                    self.panel._known_rooms.get(chat) if self.panel else chat
                )
                def _safe_collect():
                    try:
                        self.panel.collect_live_utterance(
                            chat,
                            g_name,
                            trigger,
                            clean_rep,
                            uid,
                            int(msg_time) if isinstance(msg_time, (int, float)) and msg_time > 0 else None,
                        )
                    except Exception as exc:
                        print("auto_collect skipped:", type(exc).__name__)

                self._track(asyncio.to_thread(_safe_collect), background=True)

        room = self.rooms[chat]
        plain_share = (shared_link or parsed.is_card_share) and not (named or parsed.mentioned_me)
        if not private and (parsed.other_mention or plain_share):
            if not room.direct:
                room.generation += 1
                room.clear_turn()
            return
        if direct:
            room.interrupt += 1
        if not private and direct and STOP_TURN.match(text.replace(self.name, "").strip()):
            room.generation += 1
            room.clear_turn()
            return

        command = re.fullmatch(
            re.escape(self.name)
            + r"[，, ]*(说话|取消闭嘴|解除静音|闭嘴|静音)\s*(?:(\d{1,3})(m|h))?[！!。]?",
            text,
        )
        if command and uid == self.owner:
            word, n, unit = command.groups()
            room.mute_until = (
                time.time() + int(n or 2) * (60 if unit == "m" else 3600)
                if word in ("闭嘴", "静音")
                else 0
            )
            room.generation += 1
            room.clear_turn()
            print("mute changed:", bool(room.mute_until))
            if word != "说话":
                return

        if not private and cfg and not cfg.get("live_reply", True):
            return
        if room.mute_until > time.time():
            return
        if room.direct and not direct and uid != room.caller:
            return
        if direct:
            room.caller = uid

        room.follow = None
        room.through = mid
        room.unknown_parent = parsed.reply_id if direct and not parent else None
        if parent and (direct or not room.direct):
            room.quote = (mid, parent)
        elif direct:
            room.quote = None
        room.direct |= direct
        delay = 0.2 if private else 1.8 if room.direct else GROUP_PAUSE
        self.schedule("private" if private else "group", raw_chat_id, room, delay, store_chat=chat)

    def schedule(self, chat_type, chat_id, room, delay, store_chat=None):
        room.generation += 1
        chat_key = store_chat or chat_id
        self._track(self.respond(chat_type, chat_id, chat_key, room, room.generation, delay))

    async def respond(self, chat_type, chat_id, chat, room, generation, delay):
        private = chat_type == "private"
        await asyncio.sleep(delay)
        async with room.lock:
            if generation != room.generation or room.handled_generation == generation:
                return
            room.handled_generation = generation
            direct = room.direct
            follow, target = room.follow, room.through

            interrupt = room.interrupt
            reserved = set()

            def ready(now, continuing=False):
                # Once the first message lands, unrelated group traffic needn't cut the reply short.
                if room.interrupt != interrupt or (not continuing and generation != room.generation) or now < room.mute_until:
                    return False
                if not private and self.panel:
                    snap = self.panel.snapshot(chat)
                    if snap.get("disabled") or not snap.get("live_reply", True):
                        return False
                return True

            def record(outcome):
                print("group decision", datetime.now(TZ).strftime("%H:%M:%S"), str(chat)[-6:], outcome)

            try:
                if not ready(time.time()):
                    return
                if direct and room.last_sent:
                    await asyncio.sleep(max(0, room.last_sent + 3 - time.time()))
                now = time.time()
                if not ready(now):
                    return
                config = self.panel.snapshot(chat) if self.panel else None
                if config and config.get("disabled") and not private:
                    return
                intervals = config["intervals"] if config else None
                quiet_hours = config.get("quiet_hours") if config else None
                if config and hasattr(self.send, "stickers"):
                    self.send.stickers = dict(config["keys"])

                options = None
                if not direct:
                    eligible = {
                        k
                        for k in PROACTIVE_INTERVAL
                        if self.store.can_interject(chat, now, False, k, intervals, quiet_hours)
                    }
                    options = {k for k in eligible if room.has_space(k, now)}
                    if follow:
                        options &= {"react"}
                        if self.store.answered(chat, target):
                            return
                    if not options:
                        if not in_active_hours(datetime.fromtimestamp(now, TZ).hour, quiet_hours):
                            record("quiet_hours")
                        else:
                            record("window_full" if eligible else "cooldown")
                        return

                rows = self.store.recent(
                    chat,
                    room.quote,
                    through=None if follow else target,
                    group=not private,
                    pin=target if follow else None,
                )
                if not rows:
                    return
                link_request = (
                    not private
                    and direct
                    and (
                        LINK.search(rows[-1][2])
                        or LINK_TOPIC.search(rows[-1][2])
                        or (room.quote and LINK.search(room.quote[1][2]))
                    )
                )
                cue = (target, follow) if follow else None
                visual = None
                if self.vision and self.engine.vision and not follow and not link_request:
                    quote_id = room.quote[1][0] if room.quote else None
                    ref = self.store.media_for(
                        chat, target, quote_id or room.unknown_parent, rows[-1][2]
                    )
                    if (
                        not ref
                        and room.unknown_parent
                        and direct
                        and not re.search(r"发.{0,5}表情包", rows[-1][2])
                    ):
                        ref = (room.unknown_parent, [])
                    if ref:
                        image_mid, files = ref
                        try:
                            visual = await self.vision.describe(
                                chat, image_mid, files, lambda: ready(time.time())
                            )
                        except TimeoutError:
                            print("vision timeout")
                        if not ready(time.time()):
                            return
                        if not visual and not direct and image_mid == target:
                            record("media_unavailable")
                            return

                corpus_hits = []
                if self.panel and not follow and (direct or "reply" in options):
                    corpus_hits, _ = await search_corpus_for_rows(
                        self.panel,
                        rows,
                        self.engine,
                        direct,
                        config,
                        chat,
                        exclude_current=True,
                    )
                    if not ready(time.time()):
                        return

                action = await self.engine.decide(
                    rows,
                    direct,
                    private=private,
                    options=options,
                    timing=self.store.timing(chat, rows),
                    owner_reaction=cue,
                    corpus_hits=corpus_hits,
                    **({"config": config} if config else {}),
                    **({"visual": visual} if visual else {}),
                )
                if not ready(time.time()):
                    return
                if corpus_hits:
                    print(
                        "selection", "context", len(rows), "candidates", len(corpus_hits),
                        "via", action.get("via", "unknown"), "action", action["action"],
                    )
                if follow and action != {"action": "react", "target": target, "emoji": follow}:
                    record("reaction_silent")
                    return
                if (
                    not direct
                    and action.get("target")
                    and self.store.answered(chat, action["target"])
                ):
                    return
                kind = "react" if action["action"] == "react" else "reply"
                if action["action"] == "silent":
                    record("silent")
                    return
                if not direct and kind not in options:
                    record("unavailable_action")
                    return

                bubbles = action.get("bubbles", [None])
                if self.panel and action.get("bubbles"):
                    # Reserve the full turn across groups, but charge cooldown only after each send.
                    keys = set(bubbles) | {"\n".join(bubbles)}
                    if keys & self.pending_replies:
                        return
                    self.pending_replies.update(keys)
                    reserved = keys
                    if await asyncio.to_thread(lambda: any(self.panel.reply_cooling(k) for k in keys)):
                        return
                for i, line in enumerate(bubbles):
                    if i:
                        await asyncio.sleep(0.9)
                    now = time.time()
                    if not ready(now, continuing=i > 0):
                        return
                    if not direct and (
                        not room.has_space(kind, now, len(bubbles) - i)
                        or not self.store.can_interject(
                            chat, now, i > 0, kind, intervals, quiet_hours
                        )
                    ):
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
                    mid = await self.send(chat_type, chat_id, outgoing, line, i)
                    if self.panel and action.get("bubbles") and line:
                        try:
                            await asyncio.to_thread(self.panel.record_corpus_usage, chat, line)
                        except Exception as exc:
                            print("record_corpus_usage skipped:", type(exc).__name__)
                    if i == 0:
                        self.store.mark_answered(chat, target, action.get("target"))
                    room.last_sent = time.time()
                    if not direct:
                        room.proactive_sent[kind].append(room.last_sent)
                    labels_map = config["labels"] if config else {}
                    saved = (
                        sticker_text(outgoing["id"], labels_map)
                        if outgoing["action"] == "sticker"
                        else line or "[" + action["emoji"] + "]"
                    )
                    self.store.add(
                        mid,
                        chat,
                        NAME,
                        saved,
                        not direct and i == 0,
                        reaction_to=action["target"] if action["action"] == "react" else None,
                    )
                    if generation == room.generation:
                        room.clear_turn()
                    print(
                        "sent",
                        action.get("source") or outgoing["action"],
                        "direct" if direct else "follow" if follow else "proactive",
                    )
            except Exception as exc:
                print("response failed:", type(exc).__name__, exc)
            finally:
                self.pending_replies.difference_update(reserved)
                if generation == room.generation:
                    room.clear_turn()
