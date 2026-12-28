"""CharacterPanel facade composing SettingsRepo, CorpusRepo, and PersonaRepo over versioned `panel.db`."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from relic.domain.settings import (
    BotSettings,
    default_settings_dict,
    effective_poke_policy,
    effective_reply_policy,
    effective_chat_model_override,
    normalize_settings,
)
from relic.storage.corpus_repo import CorpusRepo, rebuild_corpus_terms
from relic.storage.migrations import Migration, current_schema_version, exec_ddl_statements, run_migrations
from relic.storage.persona_repo import PersonaRepo
from relic.storage.settings_repo import SettingsRepo
from relic.storage.sqlite import SQLitePool


def _mig_v1_initial_panel(db: sqlite3.Connection) -> None:
    exec_ddl_statements(
        db,
        """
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
    if not any(col[1] == "file_path" for col in db.execute("PRAGMA table_info(assets)").fetchall()):
        db.execute("ALTER TABLE assets ADD COLUMN file_path TEXT DEFAULT ''")
    db.execute(
        "INSERT OR IGNORE INTO settings VALUES(1,1,?)",
        (json.dumps(default_settings_dict(), ensure_ascii=False),),
    )
    has_corpus = db.execute("SELECT 1 FROM corpus LIMIT 1").fetchone()
    has_terms = db.execute("SELECT 1 FROM corpus_terms LIMIT 1").fetchone()
    if has_corpus and not has_terms:
        rebuild_corpus_terms(db)


def _make_panel_migrations(platform: str) -> list[Migration]:
    def _mig_v2_normalize_settings_schema(db: sqlite3.Connection) -> None:
        row = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
        if not row:
            db.execute(
                "INSERT INTO settings VALUES(1,1,?)",
                (json.dumps(default_settings_dict(), ensure_ascii=False),),
            )
            return
        rev, raw = int(row[0]), row[1]
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            raise RuntimeError(f"Corrupted settings JSON in panel.db: {exc}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("Settings body in panel.db must be a JSON object")
        normalized = normalize_settings(parsed, platform=platform, strict=True)
        db.execute("DELETE FROM rooms WHERE LOWER(chat) LIKE 'private:%'")
        if parsed != normalized:
            db.execute(
                "UPDATE settings SET body=? WHERE id=1 AND rev=?",
                (json.dumps(normalized, ensure_ascii=False), rev),
            )

    return [
        Migration(1, "initial_panel_schema", _mig_v1_initial_panel),
        Migration(2, "settings_schema_v2_normalization", _mig_v2_normalize_settings_schema),
    ]


class CharacterPanel:
    """Per-character isolated data store (`data/<bot_id>/panel.db`) with sub-repositories."""

    def __init__(self, folder: Path | str, *, platform: str = "onebot_v11") -> None:
        self.folder = Path(folder)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.folder / "panel.db"
        self.platform = platform
        self.pool = SQLitePool(self.path, timeout=15.0, busy_timeout_ms=15000)
        with self.pool.connect() as db:
            run_migrations(db, _make_panel_migrations(platform))
            has_corpus = db.execute("SELECT 1 FROM corpus LIMIT 1").fetchone()
            has_terms = db.execute("SELECT 1 FROM corpus_terms LIMIT 1").fetchone()
            if has_corpus and not has_terms:
                rebuild_corpus_terms(db)

        self.settings = SettingsRepo(self.pool, platform=platform)
        self.corpus = CorpusRepo(self.pool)
        self.persona = PersonaRepo(self.pool, self.folder)
        self.cache: tuple[Any, ...] | None = None

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        with self.pool.connect() as conn:
            yield conn

    def schema_version(self) -> int:
        with self.db() as conn:
            return current_schema_version(conn)

    @property
    def known_rooms(self) -> dict[str, str]:
        return self.settings.known_rooms

    @staticmethod
    def _rebuild_terms(db: sqlite3.Connection) -> None:
        rebuild_corpus_terms(db)

    # ---- Settings & Rooms delegation ----
    def needs_room_write(self, chat: str, name: str | None = None) -> bool:
        return self.settings.needs_room_write(chat, name)

    def seen(self, chat: str, name: str | None = None) -> None:
        self.settings.seen_room(chat, name)

    def sync_rooms(self, rooms: list[tuple[str, str]]) -> None:
        self.settings.sync_rooms(rooms)

    def list_rooms(self) -> dict[str, str]:
        return self.settings.list_rooms()

    def add_asset(
        self, asset_id: str, resource: str, mid: str, ts: int, file_path: str = ""
    ) -> None:
        self.settings.add_asset(asset_id, resource, mid, ts, file_path=file_path)
        self.cache = None

    def get_asset(self, asset_id: str) -> tuple[Any, ...] | None:
        return self.settings.get_asset(asset_id)

    def list_assets(self) -> list[dict[str, Any]]:
        return self.settings.list_assets()

    def state(self) -> tuple[int, dict[str, Any]]:
        return self.settings.load_state()

    def save(self, rev: int | None, data: dict[str, Any]) -> int:
        next_rev = self.settings.save_state(rev, data)
        self.cache = None
        return next_rev

    # ---- Corpus delegation ----
    def apply_import_atomic(
        self,
        name: str,
        source_format: str,
        pairs: list[tuple[str, str, str, int]],
        target_speaker: str = "",
    ) -> tuple[str | None, int]:
        self.cache = None
        return self.corpus.apply_import_atomic(
            name, source_format, pairs, target_speaker=target_speaker
        )

    def import_corpus(
        self,
        name: str,
        source_format: str,
        pairs: list[tuple[str, str, str, int]],
        target_speaker: str = "",
    ) -> str | None:
        batch_id, _ = self.apply_import_atomic(
            name, source_format, pairs, target_speaker=target_speaker
        )
        return batch_id

    def collect_live_utterance(
        self,
        group_id: str,
        group_name: str | None,
        trigger_text: str,
        reply_text: str,
        speaker: str,
        ts: int | None = None,
    ) -> bool:
        return self.corpus.collect_live_utterance(
            group_id, group_name, trigger_text, reply_text, speaker, ts=ts
        )

    def list_batches(self) -> dict[str, Any]:
        return self.corpus.list_batches()

    def delete_batch(self, batch_id: str) -> bool:
        return self.corpus.delete_batch(batch_id)

    def record_corpus_usage(self, chat: str, reply_text: str, now: int | None = None) -> None:
        self.corpus.record_usage(chat, reply_text, now=now)

    def record_sticker_usage(self, chat: str, sticker_id: str, now: int | None = None) -> None:
        self.corpus.record_sticker_usage(chat, sticker_id, now=now)

    def get_usage_map(self, chat: str | None = None) -> dict[str, dict[str, int]]:
        return self.corpus.get_usage_map(chat)

    def _text_window(self, chat: str, reply_policy: dict[str, Any] | None) -> dict[str, int]:
        policy = reply_policy if reply_policy is not None else self.snapshot_typed(chat).reply_policy
        return {key: policy[key] for key in ("text_cooldown_sec", "text_avoid_recent_count") if key in policy}

    def get_chat_avoid_state(
        self,
        chat: str,
        *,
        sticker_ids: Iterable[str] = (),
        now: float | None = None,
        reply_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.corpus.get_chat_avoid_state(
            chat, sticker_ids=sticker_ids, now=now, **self._text_window(chat, reply_policy)
        )

    def reply_cooling(
        self,
        reply_text: str,
        chat: str | None = None,
        now: float | None = None,
        *,
        reply_policy: dict[str, Any] | None = None,
    ) -> bool:
        window = self._text_window(chat, reply_policy) if chat else {}
        return self.corpus.reply_cooling(reply_text, chat=chat, now=now, **window)

    def sticker_cooling(self, sticker_id: str, chat: str, now: float | None = None) -> bool:
        return self.corpus.sticker_cooling(sticker_id, chat, now=now)

    def get_full_unique_replies(self) -> tuple[tuple[str, ...], int, str]:
        return self.corpus.get_full_unique_replies()

    def has_corpus(self) -> bool:
        return self.corpus.has_corpus()

    def has_exact_replies(self, replies: Iterable[str]) -> bool:
        return self.corpus.has_exact_replies(replies)

    def has_vectors(self, model: str) -> bool:
        return self.corpus.has_vectors(model)

    def enrichment_status(self, model: str = "") -> dict[str, int]:
        return self.corpus.enrichment_status(model)

    def pending_enrichment(
        self, batch_id: str, limit: int, cards: bool, model: str
    ) -> list[tuple[int, int, int]]:
        return self.corpus.pending_enrichment(batch_id, limit, cards, model)

    def next_auto_card(self, after: int) -> int | None:
        return self.corpus.next_auto_card(after)

    def defer_card(self, cid: int) -> None:
        self.corpus.defer_card(cid)

    def save_card(
        self,
        cid: int,
        card: dict[str, list[str]],
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> bool:
        return self.corpus.save_card(cid, card, should_save=should_save)

    def save_vector(
        self,
        cid: int,
        model: str,
        vector: Any,
        *,
        should_save: Callable[[], bool] | None = None,
    ) -> bool:
        return self.corpus.save_vector(cid, model, vector, should_save=should_save)

    def get_all_corpus_light(self) -> list[tuple[int, str, str, bool]]:
        return self.corpus.get_all_corpus_light()

    def corpus_items(self, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        return self.corpus.corpus_items(ids)

    def search_corpus(self, query: str, top_k: int = 5) -> list[dict[str, Any]]:
        return self.corpus.search_corpus(query, top_k=top_k)

    def sample_corpus_for_profile(self, limit: int = 480) -> tuple[list[tuple[int, str, str]], int]:
        return self.corpus.sample_corpus_for_profile(limit)

    # ---- Persona memory delegation ----
    def get_persona_memory(self) -> dict[str, Any]:
        return self.persona.get_dict()

    def save_persona_memory(
        self,
        *,
        summary: str,
        traits: list[str] | tuple[str, ...] = (),
        style: str = "",
        interests: list[str] | tuple[str, ...] = (),
        catchphrases: list[str] | tuple[str, ...] = (),
        sample_count: int = 0,
        corpus_total: int = 0,
        model: str = "",
        should_save: Callable[[], bool] | None = None,
        original: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        saved = self.persona.save_profile(
            summary=summary,
            traits=traits,
            style=style,
            interests=interests,
            catchphrases=catchphrases,
            sample_count=sample_count,
            corpus_total=corpus_total,
            model=model,
            should_save=should_save,
            original=original,
        )
        self.cache = None
        return saved

    # ---- Snapshot ----
    def snapshot_typed(self, chat: str) -> BotSettings:
        with self.db() as db:
            rev = int(db.execute("SELECT rev FROM settings WHERE id=1").fetchone()[0])
            mem_row = db.execute("SELECT updated_at FROM persona_memory WHERE id=1").fetchone()
            mem_ts = int(mem_row[0]) if mem_row else 0
            cached = self.cache
            if not cached or cached[0] != (rev, mem_ts):
                rev, raw = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
                data = normalize_settings(json.loads(raw), platform=self.platform, strict=True)
                asset_rows = db.execute("SELECT id, resource, file_path FROM assets").fetchall()
                keys = {r[0]: (r[2] or r[1]) for r in asset_rows}
                stickers_enabled = bool(data["stickers_enabled"])
                labels_map = (
                    {s["id"]: s["text"] for s in data["stickers"] if s["on"] and s["id"] in keys}
                    if stickers_enabled
                    else {}
                )
                ac = data["auto_collect"]
                pc = data.get("private_chat") or {}
                bp = data.get("bot_peers") or {}
                mem_text = self.persona.get_profile().format_prompt_block()
                cached = (
                    (int(rev), mem_ts),
                    str(data.get("reply_mode") or "corpus"),
                    bool(data.get("allow_harness_tools", False)),
                    str(data.get("harness_workspace") or ""),
                    bool(data["live_reply"]),
                    bool(data.get("dry_run_in_observe", False)),
                    frozenset(data["enabled_groups"]),
                    stickers_enabled,
                    labels_map,
                    {k: keys[k] for k in labels_map},
                    data["persona"],
                    (int(data["quiet_hours"][0]), int(data["quiet_hours"][1])),
                    int(data["proactive_interval"]),
                    bool(ac.get("enabled", False)),
                    frozenset(ac.get("targets") or ()),
                    bool(pc.get("enabled", False)),
                    frozenset(pc.get("whitelist") or ()),
                    frozenset(bp.get("accounts") or ()),
                    int(bp.get("hourly_limit", 3)),
                    int(bp.get("cooldown_sec", 300)),
                    mem_text,
                    dict(data.get("reply_policy") or {}),
                    dict(data.get("poke_policy") or {}),
                    dict(data.get("group_policies") or {}),
                )
                self.cache = cached

        (
            (rev_val, _mem_ts),
            reply_mode,
            allow_harness_tools,
            harness_workspace,
            live_reply,
            dry_run_in_observe,
            enabled_groups,
            stickers_enabled,
            labels_map,
            keys,
            persona,
            quiet_hours,
            proactive_interval,
            auto_collect_enabled,
            auto_collect_targets,
            private_chat_enabled,
            private_chat_whitelist,
            bot_peer_accounts,
            bot_peer_hourly_limit,
            bot_peer_cooldown_sec,
            persona_memory,
            base_reply_policy,
            base_poke_policy,
            group_policies,
        ) = cached
        eff_policy, eff_interval = effective_reply_policy(
            base_reply_policy, group_policies, str(chat), proactive_interval
        )
        eff_poke = effective_poke_policy(base_poke_policy, group_policies, str(chat))
        is_private = str(chat).lower().startswith("private:")
        tone = (
            "语气自然轻松，短句连发像真人在私聊里聊天。"
            if is_private
            else "语气自然轻松，短句连发像真人在群里聊天。"
        )
        if persona:
            tone = tone + " 补充设定：" + persona
        return BotSettings(
            rev=rev_val,
            enabled=str(chat) in enabled_groups,
            live_reply=live_reply,
            dry_run_in_observe=dry_run_in_observe,
            stickers_enabled=stickers_enabled,
            reply_mode=reply_mode,
            allow_harness_tools=allow_harness_tools,
            harness_workspace=harness_workspace,
            labels=dict(labels_map),
            keys=dict(keys),
            persona=persona,
            persona_memory=persona_memory,
            quiet_hours=quiet_hours,
            proactive_interval=eff_interval,
            auto_collect_enabled=auto_collect_enabled,
            auto_collect_targets=auto_collect_targets,
            private_chat_enabled=private_chat_enabled,
            private_chat_whitelist=private_chat_whitelist,
            bot_peer_accounts=bot_peer_accounts,
            bot_peer_hourly_limit=bot_peer_hourly_limit,
            bot_peer_cooldown_sec=bot_peer_cooldown_sec,
            reply_policy=eff_policy,
            poke_policy=eff_poke,
            chat_model_override=None if is_private else effective_chat_model_override(group_policies, chat),
            tone=tone,
        )

    def snapshot(self, chat: str) -> dict[str, Any]:
        return self.snapshot_typed(chat).to_dict()


Panel = CharacterPanel
