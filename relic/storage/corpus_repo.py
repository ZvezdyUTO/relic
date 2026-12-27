"""Corpus repository: batches, inverted index, native burst graph, semantic cards, vectors, and cooldown."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from typing import Any, Callable, Iterable

from relic.domain.models import (
    CARD_FIELDS,
    COOLDOWN_SECONDS,
    STICKER_AVOID_RECENT_COUNT,
    STICKER_AVOID_SECONDS,
    TEXT_AVOID_RECENT_COUNT,
    TEXT_AVOID_SECONDS,
    sticker_usage_key,
    text_digest,
)
from relic.pipeline.ingestion.text_utils import retrieve_corpus_bm25, tokenize_terms
from relic.storage.sqlite import SQLitePool


def card_terms(card: dict[str, list[str]]) -> set[str]:
    return {term for field in CARD_FIELDS for text in card[field] for term in tokenize_terms(text)}


def rebuild_corpus_terms(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM corpus_terms")
    rows = db.execute(
        """SELECT id, trigger_text, reply_text, intents, emotions, topics, synthetic_triggers
           FROM corpus LEFT JOIN corpus_cards ON corpus_id=id"""
    )
    term_rows: list[tuple[str, int]] = []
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


class CorpusRepo:
    def __init__(self, pool: SQLitePool) -> None:
        self.pool = pool
        self._burst_cache: tuple[Any, dict[int, tuple[str, ...]]] | None = None
        self._light_cache: tuple[Any, list[tuple[int, str, str, bool]]] | None = None
        self._unique_cache: tuple[Any, tuple[tuple[str, ...], int, str]] | None = None

    def invalidate_caches(self) -> None:
        self._burst_cache = None
        self._light_cache = None
        self._unique_cache = None

    def _insert_corpus_in_tx(
        self,
        db: sqlite3.Connection,
        name: str,
        source_format: str,
        pairs: list[tuple[str, str, str, int]],
        target_speaker: str = "",
    ) -> str:
        batch_id = "b" + secrets.token_hex(6)
        now = int(time.time())
        db.execute(
            "INSERT INTO corpus_batches VALUES(?,?,?,?,?,?)",
            (batch_id, name[:80], source_format[:20], target_speaker[:80], len(pairs), now),
        )
        cur = db.cursor()
        term_rows: list[tuple[str, int]] = []
        for trig, rep, sp, ts in pairs:
            cur.execute(
                "INSERT INTO corpus(batch_id, trigger_text, reply_text, speaker, ts) VALUES(?,?,?,?,?)",
                (batch_id, trig, rep, sp, int(ts)),
            )
            cid = int(cur.lastrowid or 0)
            for tok in set(tokenize_terms(trig)) | set(tokenize_terms(rep)):
                term_rows.append((tok, cid))
            if len(term_rows) >= 10000:
                cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)
                term_rows.clear()
        if term_rows:
            cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", term_rows)
        return batch_id

    def apply_import_atomic(
        self,
        name: str,
        source_format: str,
        pairs: list[tuple[str, str, str, int]],
        target_speaker: str = "",
    ) -> tuple[str | None, int]:
        if not pairs:
            return None, 0
        with self.pool.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            batch_id = self._insert_corpus_in_tx(
                db, name, source_format, pairs, target_speaker=target_speaker
            )
        self.invalidate_caches()
        return batch_id, len(pairs)

    def collect_live_utterance(
        self,
        group_id: str,
        group_name: str | None,
        trigger_text: str,
        reply_text: str,
        speaker: str,
        ts: int | None = None,
    ) -> bool:
        trig = (trigger_text or "").strip()[:220]
        rep = (reply_text or "").strip()
        if not rep:
            return False
        batch_id = f"auto_g_{group_id}"
        batch_name = f"群自动收集 · {group_name or group_id}"[:80]
        now = int(ts) if ts else int(time.time())
        sp = str(speaker or "").strip()[:40]
        with self.pool.connect() as db:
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
            cid = int(cur.lastrowid or 0)
            terms = [(tok, cid) for tok in (set(tokenize_terms(trig)) | set(tokenize_terms(rep)))]
            if terms:
                cur.executemany("INSERT OR IGNORE INTO corpus_terms VALUES(?,?)", terms)
        self.invalidate_caches()
        return True

    def list_batches(self) -> dict[str, Any]:
        with self.pool.connect() as db:
            rows = db.execute(
                "SELECT id, name, source_format, target_speaker, pair_count, created_at "
                "FROM corpus_batches ORDER BY created_at DESC"
            ).fetchall()
            total = int(db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0])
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

    def delete_batch(self, batch_id: str) -> bool:
        with self.pool.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            deleted = db.execute("DELETE FROM corpus_batches WHERE id=?", (batch_id,)).rowcount
            for table in ("corpus_terms", "corpus_cards", "corpus_vectors", "card_retries"):
                db.execute(
                    f"DELETE FROM {table} WHERE corpus_id IN (SELECT id FROM corpus WHERE batch_id=?)",
                    (batch_id,),
                )
            db.execute("DELETE FROM corpus WHERE batch_id=?", (batch_id,))
        if deleted:
            self.invalidate_caches()
        return bool(deleted)

    def record_usage(self, chat: str, reply_text: str, now: int | None = None) -> None:
        stamp = int(time.time() if now is None else now)
        with self.pool.connect() as db:
            db.execute(
                """INSERT INTO corpus_usage VALUES(?,?,1,?)
                   ON CONFLICT(chat,reply_hash) DO UPDATE SET use_count=use_count+1,
                   last_used_ts=MAX(last_used_ts,excluded.last_used_ts)""",
                (str(chat), text_digest(reply_text), stamp),
            )

    def record_sticker_usage(self, chat: str, sticker_id: str, now: int | None = None) -> None:
        self.record_usage(chat, sticker_usage_key(sticker_id), now=now)

    def get_usage_map(self, chat: str | None = None) -> dict[str, dict[str, int]]:
        with self.pool.connect() as db:
            if chat is not None and str(chat):
                rows = db.execute(
                    "SELECT reply_hash, use_count, last_used_ts FROM corpus_usage WHERE chat=?",
                    (str(chat),),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT reply_hash, SUM(use_count), MAX(last_used_ts) FROM corpus_usage GROUP BY reply_hash"
                ).fetchall()
            return {
                str(key): {"use_count": int(count), "last_used_ts": int(ts)}
                for key, count, ts in rows
            }

    def get_chat_avoid_state(
        self,
        chat: str,
        *,
        sticker_ids: Iterable[str] = (),
        now: float | None = None,
        text_cooldown_sec: int = TEXT_AVOID_SECONDS,
        text_avoid_recent_count: int = TEXT_AVOID_RECENT_COUNT,
    ) -> dict[str, Any]:
        """Use the same per-chat text window as the pre-send check, independent of stickers."""
        ts_now = float(time.time() if now is None else now)
        text_cutoff = ts_now - text_cooldown_sec
        sticker_cutoff = ts_now - STICKER_AVOID_SECONDS
        sticker_hash_to_id = {
            text_digest(sticker_usage_key(str(sid))): str(sid)
            for sid in sticker_ids
            if str(sid)
        }
        with self.pool.connect() as db:
            rows = db.execute(
                "SELECT reply_hash, last_used_ts FROM corpus_usage WHERE chat=? ORDER BY last_used_ts DESC, reply_hash",
                (str(chat),),
            ).fetchall()

        text_hashes: set[str] = set()
        text_order: list[str] = []
        avoid_stickers: set[str] = set()
        for idx, (raw_hash, raw_ts) in enumerate(rows):
            h = str(raw_hash)
            used_ts = float(raw_ts or 0)
            sid = sticker_hash_to_id.get(h)
            if sid is not None:
                if idx < STICKER_AVOID_RECENT_COUNT or used_ts > sticker_cutoff:
                    avoid_stickers.add(sid)
            elif text_cooldown_sec and (idx < text_avoid_recent_count or used_ts > text_cutoff):
                text_hashes.add(h)
                text_order.append(h)
        return {
            "text_hashes": text_hashes,
            "text_order": text_order,
            "sticker_ids": avoid_stickers,
        }

    def reply_cooling(
        self,
        reply_text: str,
        chat: str | None = None,
        now: float | None = None,
        *,
        text_cooldown_sec: int = TEXT_AVOID_SECONDS,
        text_avoid_recent_count: int = TEXT_AVOID_RECENT_COUNT,
    ) -> bool:
        if chat and not text_cooldown_sec:
            return False
        ts_now = float(time.time() if now is None else now)
        digest = text_digest(reply_text)
        with self.pool.connect() as db:
            if chat is not None and str(chat):
                cutoff = ts_now - text_cooldown_sec
                if db.execute(
                    "SELECT 1 FROM corpus_usage WHERE chat=? AND reply_hash=? AND last_used_ts>? LIMIT 1",
                    (str(chat), digest, cutoff),
                ).fetchone():
                    return True
                if not text_avoid_recent_count:
                    return False
                recent_rows = db.execute(
                    "SELECT reply_hash FROM corpus_usage WHERE chat=? ORDER BY last_used_ts DESC, reply_hash LIMIT ?",
                    (str(chat), text_avoid_recent_count),
                ).fetchall()
                return any(str(r[0]) == digest for r in recent_rows)
            return bool(
                db.execute(
                    "SELECT 1 FROM corpus_usage WHERE reply_hash=? AND last_used_ts>? LIMIT 1",
                    (digest, ts_now - COOLDOWN_SECONDS),
                ).fetchone()
            )

    def sticker_cooling(self, sticker_id: str, chat: str, now: float | None = None) -> bool:
        ts_now = float(time.time() if now is None else now)
        digest = text_digest(sticker_usage_key(sticker_id))
        with self.pool.connect() as db:
            if db.execute(
                "SELECT 1 FROM corpus_usage WHERE chat=? AND reply_hash=? AND last_used_ts>? LIMIT 1",
                (str(chat), digest, ts_now - STICKER_AVOID_SECONDS),
            ).fetchone():
                return True
            recent_rows = db.execute(
                "SELECT reply_hash FROM corpus_usage WHERE chat=? ORDER BY last_used_ts DESC, reply_hash LIMIT ?",
                (str(chat), STICKER_AVOID_RECENT_COUNT),
            ).fetchall()
            return any(str(r[0]) == digest for r in recent_rows)

    def get_full_unique_replies(self) -> tuple[tuple[str, ...], int, str]:
        """Return cached deduplicated canonical corpus utterances in stable order, total row count, and SHA256 digest."""
        with self.pool.connect() as db:
            sig = db.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM corpus").fetchone()
            if self._unique_cache and self._unique_cache[0] == sig:
                return self._unique_cache[1]
            total_rows = int(sig[0]) if sig else 0
            rows = db.execute("SELECT reply_text FROM corpus ORDER BY id ASC").fetchall()
        seen: dict[str, None] = {}
        for (raw_reply,) in rows:
            if isinstance(raw_reply, str) and raw_reply.strip():
                seen.setdefault(raw_reply, None)
        unique_replies = tuple(seen.keys())
        hasher = hashlib.sha256()
        for idx, line in enumerate(unique_replies, 1):
            hasher.update(f"{idx}:{line}\n".encode("utf-8"))
        result = (unique_replies, total_rows, hasher.hexdigest()[:16])
        self._unique_cache = (sig, result)
        return result

    def has_corpus(self) -> bool:
        with self.pool.connect() as db:
            return bool(db.execute("SELECT 1 FROM corpus LIMIT 1").fetchone())

    def has_exact_replies(self, replies: Iterable[str]) -> bool:
        """Verify that every candidate reply string exists verbatim in `corpus.reply_text`."""
        targets = list(dict.fromkeys(str(r) for r in replies if r is not None))
        if not targets:
            return False
        marks = ",".join("?" for _ in targets)
        with self.pool.connect() as db:
            found = {
                str(r[0])
                for r in db.execute(
                    f"SELECT DISTINCT reply_text FROM corpus WHERE reply_text IN ({marks})",
                    targets,
                ).fetchall()
            }
        return all(t in found for t in targets)

    def has_vectors(self, model: str) -> bool:
        with self.pool.connect() as db:
            return bool(
                db.execute("SELECT 1 FROM corpus_vectors WHERE model=? LIMIT 1", (model,)).fetchone()
            )

    def enrichment_status(self, model: str = "") -> dict[str, int]:
        with self.pool.connect() as db:
            vector_count = "SELECT COUNT(*) FROM corpus_vectors" + (" WHERE model=?" if model else "")
            row = db.execute(
                f"""SELECT (SELECT COUNT(*) FROM corpus), (SELECT COUNT(*) FROM corpus_cards),
                           ({vector_count})""",
                (model,) if model else (),
            ).fetchone()
        return {
            "total": int(row[0]),
            "cards_done": int(row[1]),
            "vectors_done": int(row[2]),
        }

    def pending_enrichment(
        self,
        batch_id: str,
        limit: int,
        cards: bool,
        model: str,
    ) -> list[tuple[int, int, int]]:
        with self.pool.connect() as db:
            return db.execute(
                """SELECT c.id, (? AND k.corpus_id IS NULL), (? != '' AND v.corpus_id IS NULL)
                   FROM corpus c LEFT JOIN corpus_cards k ON c.id=k.corpus_id
                   LEFT JOIN corpus_vectors v ON c.id=v.corpus_id AND v.model=?
                   WHERE (?='' OR c.batch_id=?) AND
                         ((? AND k.corpus_id IS NULL) OR (? != '' AND v.corpus_id IS NULL))
                   ORDER BY c.id LIMIT ?""",
                (cards, model, model, batch_id, batch_id, cards, model, limit),
            ).fetchall()

    def next_auto_card(self, after: int) -> int | None:
        with self.pool.connect() as db:
            row = db.execute(
                """SELECT c.id FROM corpus c LEFT JOIN corpus_cards k ON k.corpus_id=c.id
                   LEFT JOIN card_retries r ON r.corpus_id=c.id
                   WHERE c.id>? AND k.corpus_id IS NULL AND (r.retry_after IS NULL OR r.retry_after<=?)
                   ORDER BY c.id LIMIT 1""",
                (after, int(time.time())),
            ).fetchone()
        return int(row[0]) if row else None

    def defer_card(self, cid: int) -> None:
        with self.pool.connect() as db:
            now = int(time.time())
            db.execute(
                """INSERT INTO card_retries
                   SELECT id,1,?+60 FROM corpus WHERE id=? AND NOT EXISTS
                     (SELECT 1 FROM corpus_cards WHERE corpus_id=?)
                   ON CONFLICT(corpus_id) DO UPDATE SET attempts=attempts+1,
                   retry_after=?+MIN(21600,60*(1 << MIN(attempts,9)))""",
                (now, cid, cid, now),
            )

    def save_card(
        self,
        cid: int,
        card: dict[str, list[str]],
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> bool:
        with self.pool.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if should_save is not None and not should_save():
                return False
            inserted = db.execute(
                """INSERT OR IGNORE INTO corpus_cards
                   SELECT id,?,?,?,?,? FROM corpus WHERE id=?""",
                (*[json.dumps(card[k], ensure_ascii=False) for k in CARD_FIELDS], int(time.time()), cid),
            ).rowcount
            if inserted:
                db.execute("DELETE FROM card_retries WHERE corpus_id=?", (cid,))
                db.executemany(
                    "INSERT OR IGNORE INTO corpus_terms VALUES(?,?)",
                    ((term, cid) for term in card_terms(card)),
                )
            return bool(inserted)

    def save_vector(
        self,
        cid: int,
        model: str,
        vector: Any,
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> bool:
        with self.pool.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if should_save is not None and not should_save():
                return False
            db.execute(
                "INSERT OR REPLACE INTO corpus_vectors SELECT id,?,?,? FROM corpus WHERE id=?",
                (model, len(vector), vector.tobytes(), cid),
            )
            return True

    def _get_burst_map(self, db: sqlite3.Connection) -> dict[int, tuple[str, ...]]:
        sig = db.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM corpus").fetchone()
        if self._burst_cache and self._burst_cache[0] == sig:
            return self._burst_cache[1]
        rows = db.execute(
            "SELECT id, batch_id, speaker, ts, reply_text FROM corpus WHERE ts > 0 ORDER BY batch_id, ts, id"
        ).fetchall()
        burst_map: dict[int, tuple[str, ...]] = {}
        group: list[tuple[int, str]] = []
        prev_key: tuple[str, str] | None = None
        prev_ts = 0

        def _flush(g: list[tuple[int, str]]) -> None:
            if 2 <= len(g) <= 5:
                texts = [x[1].strip() for x in g if x[1] and x[1].strip()]
                if not (2 <= len(texts) <= 5):
                    return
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

    def get_all_corpus_light(self) -> list[tuple[int, str, str, bool]]:
        with self.pool.connect() as db:
            sig = db.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM corpus").fetchone()
            if self._light_cache and self._light_cache[0] == sig:
                return self._light_cache[1]
            burst_map = self._get_burst_map(db)
            rows = [
                (int(cid), trig, rep, int(cid) in burst_map)
                for cid, trig, rep in db.execute(
                    "SELECT id, trigger_text, reply_text FROM corpus ORDER BY id ASC"
                ).fetchall()
            ]
            self._light_cache = (sig, rows)
            return rows

    def corpus_items(self, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        id_tuple = tuple(ids)
        if not id_tuple:
            return {}
        marks = ",".join("?" for _ in id_tuple)
        with self.pool.connect() as db:
            burst_map = self._get_burst_map(db)
            rows = db.execute(
                f"""SELECT id,trigger_text,reply_text,speaker,intents,emotions,topics,synthetic_triggers
                    FROM corpus LEFT JOIN corpus_cards ON id=corpus_id WHERE id IN ({marks})""",
                id_tuple,
            ).fetchall()
            return {
                int(cid): dict(
                    id=int(cid),
                    trigger=trig,
                    reply=rep,
                    speaker=sp,
                    burst=list(burst_map[int(cid)]) if int(cid) in burst_map else [],
                    **{k: json.loads(v) if v else [] for k, v in zip(CARD_FIELDS, fields)},
                )
                for cid, trig, rep, sp, *fields in rows
            }

    def search_corpus(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        q_clean = (query or "").strip()
        q_terms = list(dict.fromkeys(tokenize_terms(q_clean)))[:64]
        if not q_terms and not q_clean:
            return []
        with self.pool.connect() as db:
            total_docs = int(db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0])
            if not total_docs:
                return []
            ids: dict[int, None] = {}
            if q_clean:
                exact_rows = db.execute(
                    "SELECT id FROM corpus "
                    "WHERE trigger_text=? OR (trigger_text='' AND reply_text=?) "
                    "ORDER BY id DESC LIMIT 50",
                    (q_clean, q_clean),
                ).fetchall()
                ids.update(dict.fromkeys(int(cid) for cid, in exact_rows))

            df_map: dict[str, int] = {}
            if q_terms:
                placeholders = ",".join("?" for _ in q_terms)
                df_map = {
                    str(t): int(c)
                    for t, c in db.execute(
                        f"SELECT term, COUNT(*) FROM corpus_terms WHERE term IN ({placeholders}) GROUP BY term",
                        q_terms,
                    ).fetchall()
                }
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
                    ids.update(dict.fromkeys(int(cid) for cid, in indexed_rows))
        items = self.corpus_items(ids)
        docs: list[tuple[str, str, int]] = []
        for cid in ids:
            if cid not in items:
                continue
            item = items[cid]
            docs.append((item["trigger"], item["reply"], cid))
            for field in CARD_FIELDS:
                docs.extend((text, item["reply"], cid) for text in item[field])
        ranked = retrieve_corpus_bm25(
            query, docs, top_k=len(docs), total_docs=total_docs, df_map=df_map
        )
        best: dict[tuple[str, str], dict[str, Any]] = {}
        for hit in ranked:
            item = items[hit["speaker"]]
            key = (item["trigger"], item["reply"])
            best.setdefault(key, dict(item, score=hit["score"]))
            if len(best) >= top_k:
                break
        return list(best.values())

    def sample_corpus_for_profile(self, limit: int = 480) -> tuple[list[tuple[int, str, str]], int]:
        with self.pool.connect() as db:
            total = int(db.execute("SELECT COUNT(*) FROM corpus").fetchone()[0])
            if not total:
                return [], 0
            rows = [
                (int(cid), trig, rep)
                for cid, trig, rep in db.execute(
                    "SELECT id, trigger_text, reply_text FROM corpus ORDER BY id ASC"
                ).fetchall()
            ]
        informative = [(cid, trig, rep) for cid, trig, rep in rows if 5 <= len(rep.strip()) <= 160]
        pool = informative if len(informative) >= min(limit, total) else rows
        if len(pool) <= limit:
            return pool, total
        step = len(pool) / limit
        return [pool[min(int(i * step), len(pool) - 1)] for i in range(limit)], total
