"""Persona memory repository: SQLite persistence and atomic 0600 persona_memory.md mirror."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from relic.domain.models import PersonaProfile
from relic.storage.sqlite import SQLitePool


class PersonaConflict(RuntimeError):
    """A manual edit was based on an outdated profile."""


class PersonaRepo:
    def __init__(self, pool: SQLitePool, folder: Path) -> None:
        self.pool = pool
        self.folder = folder
        self._write_lock = threading.Lock()

    def get_profile(self) -> PersonaProfile:
        with self.pool.connect() as db:
            return self._read_profile(db)

    @staticmethod
    def _read_profile(db: sqlite3.Connection) -> PersonaProfile:
        row = db.execute(
            """SELECT summary, traits, style, interests, catchphrases,
                      sample_count, corpus_total, model, updated_at
               FROM persona_memory WHERE id=1"""
        ).fetchone()
        if not row:
            return PersonaProfile()
        return PersonaProfile(
            summary=row[0] or "",
            traits=json.loads(row[1] or "[]"),
            style=row[2] or "",
            interests=json.loads(row[3] or "[]"),
            catchphrases=json.loads(row[4] or "[]"),
            sample_count=int(row[5] or 0),
            corpus_total=int(row[6] or 0),
            model=row[7] or "",
            updated_at=int(row[8] or 0),
        )

    def get_dict(self) -> dict[str, Any]:
        return self.get_profile().to_dict()

    def _write_markdown_unlocked(self, profile: PersonaProfile) -> None:
        md_lines = [
            "# Relic 人物记忆档案",
            "",
            f"- 抽样样本：{int(profile.sample_count)} / {int(profile.corpus_total)}",
            f"- 生成模型：{profile.model or '-'}",
            "",
            "## 人物画像",
            profile.summary or "（空）",
            "",
            "## 性格标签",
            "、".join(profile.traits) if profile.traits else "（无）",
            "",
            "## 说话风格",
            profile.style or "（无）",
            "",
            "## 关注话题与圈子",
            "、".join(profile.interests) if profile.interests else "（无）",
            "",
            "## 常见表达习惯",
            "、".join(profile.catchphrases) if profile.catchphrases else "（无）",
            "",
        ]
        md_path = self.folder / "persona_memory.md"
        tmp = self.folder / f".persona_memory.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(md_lines))
            tmp.replace(md_path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def sync_markdown_mirror(self) -> None:
        """Synchronize persona_memory.md atomically from the latest SQLite persona_memory row."""
        with self._write_lock:
            prof = self.get_profile()
            if prof.summary or prof.traits or prof.style or prof.interests or prof.catchphrases:
                self._write_markdown_unlocked(prof)

    def save_profile(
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
        clean_summary = str(summary or "").strip()[:1600]
        clean_style = str(style or "").strip()[:600]
        clean_traits = [str(x).strip()[:40] for x in (traits or ()) if str(x).strip()][:12]
        clean_interests = [str(x).strip()[:40] for x in (interests or ()) if str(x).strip()][:16]
        clean_catch = [str(x).strip()[:60] for x in (catchphrases or ()) if str(x).strip()][:20]
        clean_model = str(model or "")[:120]

        with self._write_lock:
            now = int(time.time())
            with self.pool.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if should_save is not None and not should_save():
                    return self.get_dict()
                if original is not None:
                    # Timestamps have one-second resolution. Compare the entire snapshot under the write lock.
                    current = self._read_profile(db)
                    if current.to_dict() != original:
                        raise PersonaConflict("人物记忆已更新，请刷新后重试")
                    sample_count, corpus_total = current.sample_count, current.corpus_total
                    clean_model = current.model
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
                        clean_model,
                        now,
                    ),
                )
            if should_save is not None and not should_save():
                return self.get_dict()
            latest = self.get_profile()
            self._write_markdown_unlocked(latest)
            return latest.to_dict()
