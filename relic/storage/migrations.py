"""Explicit versioned SQLite schema migration framework (`schema_migrations`) without implicit commits."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


def exec_ddl_statements(db: sqlite3.Connection, sql_block: str) -> None:
    """Execute SQL statements individually using sqlite3.complete_statement() without implicit COMMIT."""
    buf: list[str] = []
    for line in sql_block.splitlines(keepends=True):
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("--")):
            continue
        buf.append(line)
        candidate = "".join(buf)
        if sqlite3.complete_statement(candidate):
            stmt = candidate.strip()
            buf.clear()
            if stmt and stmt != ";":
                db.execute(stmt)
    rem = "".join(buf).strip()
    if rem:
        db.execute(rem)


def ensure_migrations_table(db: sqlite3.Connection) -> set[int]:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations(
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at REAL NOT NULL
        )
        """
    )
    return {int(row[0]) for row in db.execute("SELECT version FROM schema_migrations").fetchall()}


def run_migrations(db: sqlite3.Connection, migrations: list[Migration]) -> list[int]:
    """Run all unapplied migrations in strictly ascending version order inside IMMEDIATE transactions."""
    db.execute("PRAGMA journal_mode=WAL")
    ordered = sorted(migrations, key=lambda m: m.version)
    expected_versions = list(range(1, len(ordered) + 1))
    actual_versions = [m.version for m in ordered]
    if actual_versions != expected_versions:
        raise ValueError(
            f"Migrations must form a contiguous 1..N sequence, got {actual_versions}"
        )
    max_known = ordered[-1].version if ordered else 0

    newly_applied: list[int] = []
    for mig in ordered:
        in_tx = db.in_transaction
        if not in_tx:
            db.execute("BEGIN IMMEDIATE")
        try:
            applied = ensure_migrations_table(db)
            if applied and max(applied) > max_known:
                raise RuntimeError(
                    f"Database schema version {max(applied)} is newer than supported {max_known}"
                )
            if mig.version in applied:
                if not in_tx:
                    db.execute("COMMIT")
                continue
            mig.apply(db)
            db.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES(?, ?, ?)",
                (mig.version, mig.name, time.time()),
            )
            if not in_tx:
                db.execute("COMMIT")
            newly_applied.append(mig.version)
        except Exception:
            if db.in_transaction and not in_tx:
                db.execute("ROLLBACK")
            raise
    return newly_applied


def current_schema_version(db: sqlite3.Connection) -> int:
    ensure_migrations_table(db)
    row = db.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(row[0]) if row else 0
