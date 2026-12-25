"""Per-bot tuning, quotes, stickers, room overrides, and full-corpus indexed search."""

import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from importer import retrieve_corpus, tokenize_terms

COOLDOWN = 3 * 3600
CARD_FIELDS = ("intents", "emotions", "topics", "synthetic_triggers")


def card_terms(card):
    return {term for field in CARD_FIELDS for text in card[field] for term in tokenize_terms(text)}

CATALOG = {
    "q01": "在，刚接上信号",
    "q02": "这就有意思了",
    "q03": "收到，正在消化",
    "q04": "表我填完了\n负在哪领",
    "q05": "好耶",
    "q06": "五分钟是人均的",
    "q07": "我精神上报名了",
    "q08": "这弹簧装反了吧",
    "q04a": "减负这事也得留痕",
    "q04b": "第一条建议\n把这张表减了",
    "q06a": "你们来了十个人吧",
    "q06b": "说好五分钟\n也没说是总价啊",
    "q07a": "今天先不了",
    "q07b": "我自愿\n替大家先下班",
    "q08a": "弹的是下班时间",
    "q08b": "早上是打卡\n晚上是开盲盒",
}
DEFAULT = [1, 1, 1, True]
DELAYS = [(600, 240), (180, 90), (75, 45)]
FUN = [
    "轻松克制，简短自然，不刻意搞笑。",
    "语气轻松，偶尔开个玩笑。",
    "喜欢开玩笑，聊到正事也会认真回。",
]
MODE = ["更喜欢用精辟短句。", "按语境选文字、贴纸或点表情。", "有贴切的表情包就优先甩图。"]


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def defaults():
    return {
        "profiles": {"0": DEFAULT.copy()},
        "bank": [[dict(id=k, text=v, on=True) for k, v in CATALOG.items()], []],
        "persona": "",
        "quiet_hours": [9, 23],
        "disabled_groups": [],
        "auto_collect": {"enabled": False, "targets": []},
        "live_reply": True,
    }


def require(ok, msg="设置格式有误，请刷新后重试"):
    if not ok:
        raise ValueError(msg)


def validate(data, groups, assets):
    require(type(data) is dict)
    allowed_keys = {
        "profiles",
        "bank",
        "persona",
        "quiet_hours",
        "disabled_groups",
        "auto_collect",
        "live_reply",
    }
    require({"profiles", "bank"}.issubset(data.keys()) and set(data.keys()).issubset(allowed_keys))

    profiles = data["profiles"]
    require(type(profiles) is dict and "0" in profiles)
    for key, p in profiles.items():
        require(key == "0" or key in groups)
        require(
            type(p) is list
            and len(p) == 4
            and type(p[3]) is bool
            and all(type(x) is int and x in range(3) for x in p[:3])
        )

    banks = data["bank"]
    require(type(banks) is list and len(banks) == 2)
    for i, bank in enumerate(banks):
        require(type(bank) is list and len(bank) <= 800)
        ids = set()
        labels = set()
        for row in bank:
            require(
                type(row) is dict and set(row) == {"id", "text", "on"} and type(row["on"]) is bool
            )
            key, text = row["id"], row["text"]
            require(isinstance(key, str) and key not in ids and isinstance(text, str))
            require(text == text.strip() and bool(text) and text not in labels)
            require(
                not re.search(
                    r"[<>@＠{}\x00-\x09\x0b-\x1f]|https?://", text, re.IGNORECASE
                )
            )
            if i == 0:
                require(key in CATALOG or re.fullmatch(r"u[a-z0-9]{6,40}", key))
                if key in CATALOG:
                    require(text == CATALOG[key])
                require(
                    len(text.splitlines()) <= 4
                    and all(0 < len(x.strip()) <= 180 for x in text.splitlines())
                )
            else:
                require(key in assets and len(text) <= 60 and "\n" not in text)
            ids.add(key)
            labels.add(text)

    persona = data.get("persona", "")
    require(isinstance(persona, str) and len(persona) <= 600)
    data["persona"] = persona.strip()

    quiet = data.get("quiet_hours", [9, 23])
    require(
        type(quiet) is list
        and len(quiet) == 2
        and all(type(h) is int and 0 <= h <= 24 for h in quiet)
    )
    data["quiet_hours"] = quiet

    disabled = data.get("disabled_groups", [])
    require(
        type(disabled) is list
        and all(isinstance(g, str) and g in groups for g in disabled)
    )
    data["disabled_groups"] = sorted(set(disabled))

    ac = data.get("auto_collect", {"enabled": False, "targets": []})
    require(type(ac) is dict and set(ac.keys()) == {"enabled", "targets"})
    require(type(ac["enabled"]) is bool)
    targets = ac["targets"]
    require(type(targets) is list and len(targets) <= 20)
    cleaned_targets = []
    for t in targets:
        require(isinstance(t, str))
        s = t.strip()
        require(bool(re.fullmatch(r"[1-9][0-9]{4,14}", s)), "自动收集目标必须为合法 QQ 号")
        if s not in cleaned_targets:
            cleaned_targets.append(s)
    data["auto_collect"] = {"enabled": ac["enabled"], "targets": cleaned_targets}
    live_reply = data.get("live_reply", True)
    require(type(live_reply) is bool)
    data["live_reply"] = live_reply
    return data


def _normalize_loaded(data):
    base = defaults()
    base["profiles"] = data.get("profiles", base["profiles"])
    base["bank"] = data.get("bank", base["bank"])
    base["persona"] = data.get("persona", "")
    base["quiet_hours"] = data.get("quiet_hours", [9, 23])
    base["disabled_groups"] = data.get("disabled_groups", [])
    ac = data.get("auto_collect")
    if isinstance(ac, dict):
        base["auto_collect"] = {
            "enabled": bool(ac.get("enabled", False)),
            "targets": [str(x).strip() for x in (ac.get("targets") or []) if str(x).strip()],
        }
    base["live_reply"] = bool(data.get("live_reply", True))
    return base


class Panel:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.folder / "panel.db"
        self.cache = None
        self._burst_cache = None
        with self.db() as db:
            db.executescript(
                """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, rev INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rooms(chat TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE IF NOT EXISTS assets(
                id TEXT PRIMARY KEY,
                resource TEXT,
                mid TEXT,
                ts INTEGER,
                file_path TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS corpus_batches(
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_format TEXT NOT NULL,
                target_speaker TEXT NOT NULL DEFAULT '',
                pair_count INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corpus(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                trigger_text TEXT NOT NULL,
                reply_text TEXT NOT NULL,
                speaker TEXT NOT NULL DEFAULT '',
                ts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS corpus_terms(
                term TEXT NOT NULL,
                corpus_id INTEGER NOT NULL,
                PRIMARY KEY (term, corpus_id)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS corpus_cards(
                corpus_id INTEGER PRIMARY KEY,
                intents TEXT NOT NULL DEFAULT '[]',
                emotions TEXT NOT NULL DEFAULT '[]',
                topics TEXT NOT NULL DEFAULT '[]',
                synthetic_triggers TEXT NOT NULL DEFAULT '[]',
                enriched_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS card_retries(
                corpus_id INTEGER PRIMARY KEY,
                attempts INTEGER NOT NULL,
                retry_after INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS corpus_vectors(
                corpus_id INTEGER PRIMARY KEY,
                model TEXT NOT NULL,
                dim INTEGER NOT NULL,
                vec BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vectors_model ON corpus_vectors(model, dim);
            CREATE TABLE IF NOT EXISTS corpus_usage(
                chat TEXT NOT NULL,
                reply_hash TEXT NOT NULL,
                use_count INTEGER NOT NULL DEFAULT 0,
                last_used_ts INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat, reply_hash)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS persona_memory(
                id INTEGER PRIMARY KEY,
                summary TEXT NOT NULL DEFAULT '',
                traits TEXT NOT NULL DEFAULT '[]',
                style TEXT NOT NULL DEFAULT '',
                interests TEXT NOT NULL DEFAULT '[]',
                catchphrases TEXT NOT NULL DEFAULT '[]',
                sample_count INTEGER NOT NULL DEFAULT 0,
                corpus_total INTEGER NOT NULL DEFAULT 0,
                model TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_usage_reply ON corpus_usage(reply_hash,last_used_ts);
            CREATE INDEX IF NOT EXISTS idx_corpus_batch ON corpus(batch_id);
            CREATE INDEX IF NOT EXISTS idx_corpus_trigger ON corpus(trigger_text);
            CREATE INDEX IF NOT EXISTS idx_corpus_reply ON corpus(reply_text);
            CREATE INDEX IF NOT EXISTS idx_corpus_terms_id ON corpus_terms(corpus_id);
            """
            )
            if not any(col[1] == "file_path" for col in db.execute("PRAGMA table_info(assets)")):
                db.execute("ALTER TABLE assets ADD COLUMN file_path TEXT DEFAULT ''")
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES(1,1,?)",
                (json.dumps(defaults(), ensure_ascii=False),),
            )
            self._known_rooms = dict(db.execute("SELECT chat, name FROM rooms").fetchall())
            # Backfill inverted index if upgrading an existing database with corpus rows
            has_corpus = db.execute("SELECT 1 FROM corpus LIMIT 1").fetchone()
            has_terms = db.execute("SELECT 1 FROM corpus_terms LIMIT 1").fetchone()
            if has_corpus and not has_terms:
                self._rebuild_terms(db)

    @staticmethod
    def _rebuild_terms(db):
        db.execute("DELETE FROM corpus_terms")
        rows = db.execute("""SELECT id, trigger_text, reply_text, intents, emotions, topics, synthetic_triggers
                             FROM corpus LEFT JOIN corpus_cards ON corpus_id=id""")
        term_rows = []
        for cid, trig, rep, *fields in rows:
            terms = set(tokenize_terms(trig)) | set(tokenize_terms(rep))
            if fields[0] is not None:
                terms.update(card_terms(dict(zip(CARD_FIELDS, map(json.loads, fields)))))
            for tok in terms:
                term_rows.append((tok, cid))
            if len(term_rows) >= 10000:
                db.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)
                term_rows.clear()
        if term_rows:
            db.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("PRAGMA busy_timeout=15000")
            yield db

    def needs_room_write(self, chat, name=None):
        existing = self._known_rooms.get(chat)
        if existing is None:
            return True
        if name and name != chat and existing != name:
            return True
        return False

    def seen(self, chat, name=None):
        if not self.needs_room_write(chat, name):
            return
        final_name = name if (name and name != chat) else self._known_rooms.get(chat, chat)
        with self.db() as db:
            if name and name != chat:
                db.execute("INSERT OR REPLACE INTO rooms VALUES(?,?)", (chat, name))
            else:
                db.execute("INSERT OR IGNORE INTO rooms VALUES(?,?)", (chat, name or chat))
        self._known_rooms[chat] = final_name

    def sync_rooms(self, rooms):
        if not rooms:
            return
        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO rooms VALUES(?,?)", rooms)
        for gid, gname in rooms:
            self._known_rooms[gid] = gname

    def add_asset(self, asset_id, resource, mid, ts, file_path=""):
        with self.db() as db:
            db.execute(
                """INSERT INTO assets(id, resource, mid, ts, file_path) VALUES(?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     file_path=CASE WHEN excluded.file_path != '' THEN excluded.file_path ELSE assets.file_path END,
                     ts=MAX(assets.ts, excluded.ts)""",
                (asset_id, resource, mid, int(ts), file_path),
            )

    def get_asset(self, asset_id):
        with self.db() as db:
            return db.execute(
                "SELECT id, resource, mid, ts, file_path FROM assets WHERE id=?", (asset_id,)
            ).fetchone()

    def state(self):
        with self.db() as db:
            rev, raw = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
        return rev, _normalize_loaded(json.loads(raw))

    def save(self, rev, data):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            groups = {x[0] for x in db.execute("SELECT chat FROM rooms")}
            assets = {x[0] for x in db.execute("SELECT id FROM assets")}
            validate(data, groups, assets)
            if (
                type(rev) is not int
                or not db.execute(
                    "UPDATE settings SET rev=rev+1, body=? WHERE id=1 AND rev=?",
                    (json.dumps(data, ensure_ascii=False), rev),
                ).rowcount
            ):
                raise RuntimeError("其他页面已保存，请刷新再改")
        self.cache = None
        return rev + 1

    def _insert_corpus_in_tx(self, db, name, source_format, pairs, target_speaker=""):
        batch_id = "b" + secrets.token_hex(6)
        now = int(time.time())
        db.execute(
            "INSERT INTO corpus_batches VALUES(?,?,?,?,?,?)",
            (batch_id, name[:80], source_format[:20], target_speaker[:80], len(pairs), now),
        )
        cur = db.cursor()
        term_rows = []
        for trig, rep, sp, ts in pairs:
            cur.execute(
                "INSERT INTO corpus(batch_id, trigger_text, reply_text, speaker, ts) VALUES(?,?,?,?,?)",
                (batch_id, trig, rep, sp, int(ts)),
            )
            cid = cur.lastrowid
            for tok in set(tokenize_terms(trig)) | set(tokenize_terms(rep)):
                term_rows.append((tok, cid))
            if len(term_rows) >= 10000:
                cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)
                term_rows.clear()
        if term_rows:
            cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)
        return batch_id

    def _add_quotes_in_tx(self, db, phrases):
        added = 0
        rev, raw = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
        data = _normalize_loaded(json.loads(raw))
        quotes = data["bank"][0]
        existing = {q["text"] for q in quotes}
        existing_ids = {q["id"] for q in quotes}
        for text in phrases:
            if len(quotes) >= 800:
                break
            if text in existing:
                continue
            qid = "u" + digest(text)[:14]
            if qid in existing_ids:
                qid = "u" + secrets.token_hex(7)
            quotes.insert(0, {"id": qid, "text": text, "on": True})
            existing.add(text)
            existing_ids.add(qid)
            added += 1
        if added:
            groups = {x[0] for x in db.execute("SELECT chat FROM rooms")}
            assets = {x[0] for x in db.execute("SELECT id FROM assets")}
            validate(data, groups, assets)
            db.execute(
                "UPDATE settings SET rev=rev+1, body=? WHERE id=1 AND rev=?",
                (json.dumps(data, ensure_ascii=False), rev),
            )
        return added

    def apply_import_atomic(self, name, source_format, pairs, quotes, target_speaker=""):
        """Atomically commit corpus batch + inverted index + optional quotes in one transaction."""
        batch_id = None
        pairs_added = 0
        quotes_added = 0
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if quotes:
                quotes_added = self._add_quotes_in_tx(db, quotes)
            if pairs:
                batch_id = self._insert_corpus_in_tx(
                    db, name, source_format, pairs, target_speaker=target_speaker
                )
                pairs_added = len(pairs)
        self.cache = None
        return batch_id, pairs_added, quotes_added

    def add_quotes_bulk(self, phrases):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            added = self._add_quotes_in_tx(db, phrases)
        self.cache = None
        return added

    def import_corpus(self, name, source_format, pairs, target_speaker=""):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._insert_corpus_in_tx(
                db, name, source_format, pairs, target_speaker=target_speaker
            )

    def collect_live_utterance(
        self, group_id, group_name, trigger_text, reply_text, speaker, ts=None
    ):
        """Incrementally persist a live group utterance from a watched QQ account into corpus."""
        trig = (trigger_text or "").strip()[:220]
        rep = (reply_text or "").strip()
        if not rep:
            return False
        batch_id = f"auto_g_{group_id}"
        batch_name = f"群自动收集 · {group_name or group_id}"[:80]
        now = int(ts) if ts else int(time.time())
        sp = str(speaker or "").strip()[:40]
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            dup = db.execute(
                "SELECT 1 FROM corpus WHERE trigger_text=? AND reply_text=? LIMIT 1",
                (trig, rep),
            ).fetchone()
            if dup:
                return False
            db.execute(
                """INSERT INTO corpus_batches(id, name, source_format, target_speaker, pair_count, created_at)
                   VALUES(?, ?, 'live_auto', ?, 1, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     name=excluded.name,
                     pair_count=corpus_batches.pair_count + 1,
                     created_at=excluded.created_at""",
                (batch_id, batch_name, sp, now),
            )
            cur = db.cursor()
            cur.execute(
                "INSERT INTO corpus(batch_id, trigger_text, reply_text, speaker, ts) VALUES(?,?,?,?,?)",
                (batch_id, trig, rep, sp, now),
            )
            cid = cur.lastrowid
            terms = [(tok, cid) for tok in (set(tokenize_terms(trig)) | set(tokenize_terms(rep)))]
            if terms:
                cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", terms)
        return True

    def list_batches(self):
        with self.db() as db:
            rows = db.execute(
                "SELECT id, name, source_format, target_speaker, pair_count, created_at "
                "FROM corpus_batches ORDER BY created_at DESC"
            ).fetchall()
            total = db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
        return {
            "total_pairs": total,
            "batches": [
                {
                    "id": r[0],
                    "name": r[1],
                    "format": r[2],
                    "target_speaker": r[3],
                    "pair_count": r[4],
                    "created_at": r[5],
                }
                for r in rows
            ],
        }

    def delete_batch(self, batch_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            deleted = db.execute("DELETE FROM corpus_batches WHERE id=?", (batch_id,)).rowcount
            for table in ("corpus_terms", "corpus_cards", "corpus_vectors", "card_retries"):
                db.execute(
                    f"DELETE FROM {table} WHERE corpus_id IN (SELECT id FROM corpus WHERE batch_id=?)",
                    (batch_id,),
                )
            db.execute("DELETE FROM corpus WHERE batch_id=?", (batch_id,))
        return bool(deleted)

    def record_corpus_usage(self, chat, reply_text, now=None):
        stamp = int(time.time() if now is None else now)
        with self.db() as db:
            db.execute(
                """INSERT INTO corpus_usage VALUES(?,?,1,?)
                   ON CONFLICT(chat,reply_hash) DO UPDATE SET use_count=use_count+1,
                   last_used_ts=MAX(last_used_ts,excluded.last_used_ts)""",
                (str(chat), digest(reply_text), stamp),
            )

    def get_usage_map(self, chat=None):
        """Cooldown and frequency are shared by every chat of this bot."""
        with self.db() as db:
            return {key: {"use_count": count, "last_used_ts": ts} for key, count, ts in db.execute(
                "SELECT reply_hash,SUM(use_count),MAX(last_used_ts) FROM corpus_usage GROUP BY reply_hash"
            )}

    def reply_cooling(self, reply_text):
        with self.db() as db:
            return bool(db.execute(
                "SELECT 1 FROM corpus_usage WHERE reply_hash=? AND last_used_ts>? LIMIT 1",
                (digest(reply_text), time.time() - COOLDOWN),
            ).fetchone())

    def has_corpus(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM corpus LIMIT 1").fetchone())

    def has_vectors(self, model):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM corpus_vectors WHERE model=? LIMIT 1", (model,)).fetchone())

    def enrichment_status(self, model=""):
        with self.db() as db:
            vector_count = "SELECT COUNT(*) FROM corpus_vectors" + (" WHERE model=?" if model else "")
            row = db.execute(
                f"""SELECT (SELECT COUNT(*) FROM corpus), (SELECT COUNT(*) FROM corpus_cards),
                           ({vector_count})""", (model,) if model else (),
            ).fetchone()
        return dict(zip(("total", "cards_done", "vectors_done"), row))

    def pending_enrichment(self, batch_id, limit, cards, model):
        """Take a bounded snapshot of the requested work, never hold a lock during an API call."""
        with self.db() as db:
            return db.execute(
                """SELECT c.id, (? AND k.corpus_id IS NULL), (? != '' AND v.corpus_id IS NULL)
                   FROM corpus c LEFT JOIN corpus_cards k ON c.id=k.corpus_id
                   LEFT JOIN corpus_vectors v ON c.id=v.corpus_id AND v.model=?
                   WHERE (?='' OR c.batch_id=?) AND
                         ((? AND k.corpus_id IS NULL) OR (? != '' AND v.corpus_id IS NULL))
                   ORDER BY c.id LIMIT ?""",
                (cards, model, model, batch_id, batch_id, cards, model, limit),
            ).fetchall()

    def next_auto_card(self, after):
        with self.db() as db:
            row = db.execute(
                """SELECT c.id FROM corpus c LEFT JOIN corpus_cards k ON k.corpus_id=c.id
                   LEFT JOIN card_retries r ON r.corpus_id=c.id
                   WHERE c.id>? AND k.corpus_id IS NULL AND (r.retry_after IS NULL OR r.retry_after<=?)
                   ORDER BY c.id LIMIT 1""", (after, int(time.time()))
            ).fetchone()
        return row[0] if row else None

    def defer_card(self, cid):
        """Back off an individual failed row, so it cannot starve subsequent messages."""
        with self.db() as db:
            db.execute(
                """INSERT INTO card_retries
                   SELECT id,1,?+60 FROM corpus WHERE id=? AND NOT EXISTS
                     (SELECT 1 FROM corpus_cards WHERE corpus_id=?)
                   ON CONFLICT(corpus_id) DO UPDATE SET attempts=attempts+1,
                   retry_after=?+MIN(21600,60*(1 << MIN(attempts,9)))""",
                (int(time.time()), cid, cid, int(time.time())),
            )

    def save_card(self, cid, card):
        with self.db() as db:
            # A batch can be deleted while an enrichment call is in flight.
            inserted = db.execute(
                """INSERT OR IGNORE INTO corpus_cards
                   SELECT id,?,?,?,?,? FROM corpus WHERE id=?""",
                (*[json.dumps(card[k], ensure_ascii=False) for k in CARD_FIELDS], int(time.time()), cid),
            ).rowcount
            if inserted:
                db.execute("DELETE FROM card_retries WHERE corpus_id=?", (cid,))
                db.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)",
                               ((term, cid) for term in card_terms(card)))

    def save_vector(self, cid, model, vector):
        with self.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO corpus_vectors SELECT id,?,?,? FROM corpus WHERE id=?",
                (model, len(vector), vector.tobytes(), cid),
            )

    def _get_burst_map(self, db):
        """Build cached map of corpus_id -> authentic consecutive multi-bubble burst (<=25s, 2-5 lines)."""
        sig = db.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM corpus").fetchone()
        if self._burst_cache and self._burst_cache[0] == sig:
            return self._burst_cache[1]
        rows = db.execute(
            "SELECT id, batch_id, speaker, ts, reply_text FROM corpus WHERE ts > 0 ORDER BY batch_id, ts, id"
        ).fetchall()
        burst_map = {}
        group = []
        prev_key = None
        prev_ts = 0

        def _flush(g):
            if 2 <= len(g) <= 5:
                texts = [x[1].strip() for x in g if x[1] and x[1].strip()]
                if not (2 <= len(texts) <= 5):
                    return
                # Require distinct, self-contained, non-fragment burst boundaries so native bursts
                # never introduce broken half-clauses or orphan media references.
                if len(set(texts)) != len(texts) or sum(len(t) for t in texts) > 220:
                    return
                if any(
                    len(t) <= 2
                    or re.search(r"(?:如图|看图|图挂了|图裂了|点开看|上面那张|视频里)", t)
                    for t in texts
                ):
                    return
                if re.match(r"^(?:而且|但是|不过|所以|然后|另外|顺便|还有就是|也就是说)", texts[0]):
                    return
                if re.search(
                    r"(?:[,，:：、]|(?:话说|其实|比如|因为|所以|但是|不过|就是|而且|然后|顺便|感觉|我觉得|我记得|好像))$",
                    texts[-1],
                ):
                    return
                tup = tuple(texts)
                for cid, _ in g:
                    burst_map[cid] = tup

        for cid, bid, sp, ts, rep in rows:
            key = (bid, sp)
            if key == prev_key and 0 <= ts - prev_ts <= 25:
                group.append((cid, rep))
            else:
                _flush(group)
                group = [(cid, rep)]
            prev_key = key
            prev_ts = ts
        _flush(group)
        self._burst_cache = (sig, burst_map)
        return burst_map

    def get_all_corpus_light(self):
        """Return cached (id, trigger_text, reply_text, has_burst) tuples for fast local act indexing."""
        with self.db() as db:
            sig = db.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM corpus").fetchone()
            if getattr(self, "_light_cache", None) and self._light_cache[0] == sig:
                return self._light_cache[1]
            burst_map = self._get_burst_map(db)
            rows = [
                (cid, trig, rep, cid in burst_map)
                for cid, trig, rep in db.execute(
                    "SELECT id, trigger_text, reply_text FROM corpus ORDER BY id ASC"
                )
            ]
            self._light_cache = (sig, rows)
            return rows

    def corpus_items(self, ids):
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        with self.db() as db:
            burst_map = self._get_burst_map(db)
            rows = db.execute(
                f"""SELECT id,trigger_text,reply_text,speaker,intents,emotions,topics,synthetic_triggers
                    FROM corpus LEFT JOIN corpus_cards ON id=corpus_id WHERE id IN ({marks})""",
                tuple(ids),
            )
            return {
                cid: dict(
                    id=cid,
                    trigger=trig,
                    reply=rep,
                    speaker=sp,
                    burst=list(burst_map[cid]) if cid in burst_map else [],
                    **{k: json.loads(v) if v else [] for k, v in zip(CARD_FIELDS, fields)},
                )
                for cid, trig, rep, sp, *fields in rows
            }

    def search_corpus(self, query, top_k=5):
        """Full-corpus indexed candidate recall (prioritizing exact trigger matches) + BM25 ranking."""
        q_clean = (query or "").strip()
        q_terms = list(dict.fromkeys(tokenize_terms(q_clean)))[:64]
        if not q_terms and not q_clean:
            return []
        with self.db() as db:
            total_docs = db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
            if not total_docs:
                return []
            ids = {}
            # Always include exact matches first (both paired triggers and solo standalone replies)
            # so recency never evicts them.
            if q_clean:
                exact_rows = db.execute(
                    "SELECT id FROM corpus "
                    "WHERE trigger_text=? OR (trigger_text='' AND reply_text=?) "
                    "ORDER BY id DESC LIMIT 50",
                    (q_clean, q_clean),
                ).fetchall()
                ids.update(dict.fromkeys(cid for cid, in exact_rows))

            df_map = {}
            if q_terms:
                placeholders = ",".join("?" for _ in q_terms)
                df_map = dict(
                    db.execute(
                        f"SELECT term, COUNT(*) FROM corpus_terms WHERE term IN ({placeholders}) GROUP BY term",
                        q_terms,
                    ).fetchall()
                )
                if df_map:
                    indexed_rows = db.execute(
                        f"""SELECT corpus_id
                                FROM corpus_terms
                                WHERE term IN ({placeholders})
                                GROUP BY corpus_id
                                ORDER BY COUNT(*) DESC, corpus_id DESC
                                LIMIT 400""",
                        q_terms,
                    ).fetchall()
                    ids.update(dict.fromkeys(cid for cid, in indexed_rows))
        items = self.corpus_items(ids)
        # Score card fields independently so a short synthetic trigger isn't diluted by all
        # the other tags. The original trigger and speaker always come from the corpus.
        docs = []
        for cid in ids:
            if cid not in items:
                continue
            item = items[cid]
            docs.append((item["trigger"], item["reply"], cid))
            for field in CARD_FIELDS:
                docs.extend((text, item["reply"], cid) for text in item[field])
        ranked = retrieve_corpus(query, docs, top_k=len(docs), total_docs=total_docs, df_map=df_map)
        best = {}
        for hit in ranked:
            item = items[hit["speaker"]]
            key = (item["trigger"], item["reply"])
            best.setdefault(key, dict(item, score=hit["score"]))
            if len(best) >= top_k:
                break
        return list(best.values())

    def get_persona_memory(self):
        with self.db() as db:
            row = db.execute(
                """SELECT summary, traits, style, interests, catchphrases,
                          sample_count, corpus_total, model, updated_at
                   FROM persona_memory WHERE id=1"""
            ).fetchone()
        if not row:
            return {
                "summary": "",
                "traits": [],
                "style": "",
                "interests": [],
                "catchphrases": [],
                "sample_count": 0,
                "corpus_total": 0,
                "model": "",
                "updated_at": 0,
            }
        return {
            "summary": row[0] or "",
            "traits": json.loads(row[1] or "[]"),
            "style": row[2] or "",
            "interests": json.loads(row[3] or "[]"),
            "catchphrases": json.loads(row[4] or "[]"),
            "sample_count": int(row[5] or 0),
            "corpus_total": int(row[6] or 0),
            "model": row[7] or "",
            "updated_at": int(row[8] or 0),
        }

    def save_persona_memory(
        self,
        *,
        summary,
        traits=(),
        style="",
        interests=(),
        catchphrases=(),
        sample_count=0,
        corpus_total=0,
        model="",
    ):
        clean_summary = str(summary or "").strip()[:1600]
        clean_style = str(style or "").strip()[:600]
        clean_traits = [str(x).strip()[:40] for x in (traits or ()) if str(x).strip()][:12]
        clean_interests = [str(x).strip()[:40] for x in (interests or ()) if str(x).strip()][:16]
        clean_catch = [str(x).strip()[:60] for x in (catchphrases or ()) if str(x).strip()][:20]
        now = int(time.time())
        with self.db() as db:
            db.execute(
                """INSERT INTO persona_memory(
                     id, summary, traits, style, interests, catchphrases,
                     sample_count, corpus_total, model, updated_at
                   ) VALUES(1,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     summary=excluded.summary,
                     traits=excluded.traits,
                     style=excluded.style,
                     interests=excluded.interests,
                     catchphrases=excluded.catchphrases,
                     sample_count=excluded.sample_count,
                     corpus_total=excluded.corpus_total,
                     model=excluded.model,
                     updated_at=excluded.updated_at""",
                (
                    clean_summary,
                    json.dumps(clean_traits, ensure_ascii=False),
                    clean_style,
                    json.dumps(clean_interests, ensure_ascii=False),
                    json.dumps(clean_catch, ensure_ascii=False),
                    int(sample_count),
                    int(corpus_total),
                    str(model or "")[:120],
                    now,
                ),
            )
        self.cache = None
        # Persist a readable local markdown mirror alongside panel.db.
        md_lines = [
            "# 本地人物记忆档案",
            "",
            f"- 抽样样本：{int(sample_count)} / {int(corpus_total)}",
            f"- 生成模型：{model or '-'}",
            "",
            "## 人物画像",
            clean_summary or "（空）",
            "",
            "## 性格标签",
            "、".join(clean_traits) if clean_traits else "（无）",
            "",
            "## 说话风格",
            clean_style or "（无）",
            "",
            "## 关注话题与圈子",
            "、".join(clean_interests) if clean_interests else "（无）",
            "",
            "## 常见表达习惯",
            "、".join(clean_catch) if clean_catch else "（无）",
            "",
        ]
        md_path = self.folder / "persona_memory.md"
        tmp = md_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(md_lines), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(md_path)
        return self.get_persona_memory()

    @staticmethod
    def _format_persona_memory(mem):
        if not mem or not (mem.get("summary") or mem.get("style") or mem.get("traits")):
            return ""
        parts = []
        if mem.get("summary"):
            parts.append(mem["summary"])
        if mem.get("traits"):
            parts.append("性格特征：" + "、".join(mem["traits"]))
        if mem.get("style"):
            parts.append("说话风格：" + mem["style"])
        if mem.get("interests"):
            parts.append("常聊领域：" + "、".join(mem["interests"]))
        if mem.get("catchphrases"):
            parts.append("表达习惯：" + "、".join(mem["catchphrases"]))
        return "\n".join(parts)

    def sample_corpus_for_profile(self, limit=480):
        """Return evenly stratified informative corpus rows across all batches for persona profiling."""
        with self.db() as db:
            total = db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
            if not total:
                return [], 0
            rows = db.execute(
                "SELECT id, trigger_text, reply_text FROM corpus ORDER BY id ASC"
            ).fetchall()
        informative = [
            (cid, trig, rep)
            for cid, trig, rep in rows
            if 5 <= len(rep.strip()) <= 160
        ]
        pool = informative if len(informative) >= min(limit, total) else rows
        if len(pool) <= limit:
            return pool, total
        step = len(pool) / limit
        picked = [pool[min(int(i * step), len(pool) - 1)] for i in range(limit)]
        return picked, total

    def snapshot(self, chat):
        with self.db() as db:
            rev = db.execute("SELECT rev FROM settings WHERE id=1").fetchone()[0]
            mem_row = db.execute(
                "SELECT updated_at FROM persona_memory WHERE id=1"
            ).fetchone()
            mem_ts = int(mem_row[0]) if mem_row else 0
            if not self.cache or self.cache[0] != (rev, mem_ts):
                rev, raw = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
                data = _normalize_loaded(json.loads(raw))
                asset_rows = db.execute("SELECT id, resource, file_path FROM assets").fetchall()
                keys = {r[0]: (r[2] or r[1]) for r in asset_rows}
                quotes, stickers = data["bank"]
                quotes_map = {q["id"]: tuple(q["text"].splitlines()) for q in quotes if q["on"]}
                labels_map = {s["id"]: s["text"] for s in stickers if s["on"] and s["id"] in keys}
                ac = data.get("auto_collect") or {"enabled": False, "targets": []}
                mem_text = self._format_persona_memory(self.get_persona_memory())
                self.cache = (
                    (rev, mem_ts),
                    data["profiles"],
                    quotes_map,
                    labels_map,
                    {k: keys[k] for k in labels_map},
                    data["persona"],
                    tuple(data["quiet_hours"]),
                    frozenset(data["disabled_groups"]),
                    bool(ac.get("enabled", False)),
                    frozenset(ac.get("targets") or ()),
                    bool(data.get("live_reply", True)),
                    mem_text,
                )
        (
            (rev, _mem_ts),
            profiles,
            quotes_map,
            labels_map,
            keys,
            persona,
            quiet_hours,
            disabled_groups,
            auto_collect_enabled,
            auto_collect_targets,
            live_reply,
            persona_memory,
        ) = self.cache
        chatty, fun, mode, creative = profiles.get(chat, profiles["0"])
        tone = (
            FUN[fun]
            + MODE[mode]
            + ["平时话少，被问到就自然回应。", "", "有意思的话题可以主动接。"][chatty]
        )
        if persona:
            tone = tone + " 额外人设：" + persona
        return dict(
            fun=fun,
            mode=mode,
            rev=rev,
            quotes=quotes_map,
            labels=labels_map,
            keys=keys,
            creative=False,
            persona=persona,
            persona_memory=persona_memory,
            quiet_hours=quiet_hours,
            disabled=chat in disabled_groups,
            live_reply=live_reply,
            auto_collect_enabled=auto_collect_enabled,
            auto_collect_targets=auto_collect_targets,
            intervals=dict(zip(("reply", "react"), DELAYS[chatty])),
            tone=tone,
        )

    def recent(self):
        path = self.folder / "state.db"
        if not path.exists():
            return []
        cutoff = int(time.time()) - 14 * 86400
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
                texts = [
                    t
                    for (t,) in db.execute(
                        """SELECT text FROM messages WHERE speaker='机器人' AND reaction_to IS NULL
                           AND text NOT LIKE '[表情包：%' AND ts >= ? ORDER BY rowid DESC LIMIT 40""",
                        (cutoff,),
                    )
                ]
        except sqlite3.Error:
            return []
        return list(dict.fromkeys(texts))[:18]
