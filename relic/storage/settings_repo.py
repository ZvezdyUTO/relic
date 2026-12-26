"""Character settings, whitelist rooms, and sticker assets repository."""

from __future__ import annotations

import json
from typing import Any

from relic.domain.settings import default_settings_dict, normalize_settings, validate_settings
from relic.storage.sqlite import SQLitePool


class SettingsRepo:
    """Manages versioned character settings (`settings`), known rooms (`rooms`), and sticker assets (`assets`)."""

    def __init__(self, pool: SQLitePool, *, platform: str = "onebot_v11") -> None:
        self.pool = pool
        self.platform = platform
        with self.pool.connect() as db:
            self.known_rooms: dict[str, str] = dict(db.execute("SELECT chat, name FROM rooms").fetchall())

    def needs_room_write(self, chat: str, name: str | None = None) -> bool:
        existing = self.known_rooms.get(chat)
        if existing is None:
            return True
        if name and name != chat and existing != name:
            return True
        return False

    def seen_room(self, chat: str, name: str | None = None) -> None:
        if not self.needs_room_write(chat, name):
            return
        final_name = name if (name and name != chat) else self.known_rooms.get(chat, chat)
        with self.pool.connect() as db:
            if name and name != chat:
                db.execute("INSERT OR REPLACE INTO rooms VALUES(?,?)", (chat, name))
            else:
                db.execute("INSERT OR IGNORE INTO rooms VALUES(?,?)", (chat, name or chat))
        self.known_rooms[chat] = final_name

    def sync_rooms(self, rooms: list[tuple[str, str]]) -> None:
        if not rooms:
            return
        with self.pool.connect() as db:
            db.executemany(
                "INSERT INTO rooms(chat, name) VALUES(?,?) "
                "ON CONFLICT(chat) DO UPDATE SET name=excluded.name WHERE rooms.name IS NOT excluded.name",
                rooms,
            )
        for gid, gname in rooms:
            self.known_rooms[gid] = gname

    def list_rooms(self) -> dict[str, str]:
        with self.pool.connect() as db:
            return dict(db.execute("SELECT chat, name FROM rooms ORDER BY name, chat").fetchall())

    def add_asset(
        self,
        asset_id: str,
        resource: str,
        mid: str,
        ts: int,
        file_path: str = "",
    ) -> None:
        with self.pool.connect() as db:
            db.execute(
                """INSERT INTO assets(id, resource, mid, ts, file_path) VALUES(?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     file_path=CASE WHEN excluded.file_path != '' THEN excluded.file_path ELSE assets.file_path END,
                     ts=MAX(assets.ts, excluded.ts)""",
                (asset_id, resource, mid, int(ts), file_path),
            )

    def get_asset(self, asset_id: str) -> tuple[Any, ...] | None:
        with self.pool.connect() as db:
            return db.execute(
                "SELECT id, resource, mid, ts, file_path FROM assets WHERE id=?",
                (asset_id,),
            ).fetchone()

    def list_assets(self) -> list[dict[str, Any]]:
        with self.pool.connect() as db:
            return [
                {"id": k, "time": ts}
                for k, ts in db.execute("SELECT id, ts FROM assets ORDER BY ts DESC").fetchall()
            ]

    def load_state(self) -> tuple[int, dict[str, Any]]:
        with self.pool.connect() as db:
            row = db.execute("SELECT rev, body FROM settings WHERE id=1").fetchone()
            if not row:
                return 1, default_settings_dict()
            rev, raw = int(row[0]), row[1]
        parsed = json.loads(raw)
        return rev, normalize_settings(parsed, platform=self.platform, strict=True)

    def save_state(self, rev: int | None, data: dict[str, Any]) -> int:
        with self.pool.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            assets = {x[0] for x in db.execute("SELECT id FROM assets").fetchall()}
            validated = validate_settings(data, assets, platform=self.platform)
            if (
                type(rev) is not int
                or not db.execute(
                    "UPDATE settings SET rev=rev+1, body=? WHERE id=1 AND rev=?",
                    (json.dumps(validated, ensure_ascii=False), rev),
                ).rowcount
            ):
                raise RuntimeError("其他页面已保存，请刷新再改")
            for gid in validated["enabled_groups"]:
                db.execute("INSERT OR IGNORE INTO rooms VALUES(?,?)", (gid, gid))
                self.known_rooms.setdefault(gid, gid)
        return rev + 1
