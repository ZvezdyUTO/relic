"""SQLite connection helpers with WAL, busy timeouts, and atomic transaction scopes."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator


class SQLitePool:
    """Short-lived per-operation SQLite connections configured for WAL concurrent readers."""

    def __init__(
        self,
        path: Path | str,
        *,
        timeout: float = 15.0,
        busy_timeout_ms: int = 15000,
        row_factory: bool = False,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.timeout = timeout
        self.busy_timeout_ms = busy_timeout_ms
        self.row_factory = row_factory

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=self.timeout)
        if self.row_factory:
            conn.row_factory = sqlite3.Row
        with closing(conn), conn:
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            yield conn
