"""#674 / #679: per-worker generation state for the multi-subgen pool."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from .data_persistence import apply_journal_mode


class GenerationStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        apply_journal_mode(self._conn, db_path)
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get(self, worker_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT generation FROM subgen_worker_state WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def bump(self, worker_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "INSERT INTO subgen_worker_state(worker_id, generation) VALUES (?, 1) "
                "ON CONFLICT(worker_id) DO UPDATE SET generation = generation + 1 "
                "RETURNING generation",
                (worker_id,),
            ).fetchone()
        return int(row[0])

    def bump_all(self, worker_ids: Iterable[str]) -> None:
        for worker_id in worker_ids:
            self.bump(worker_id)

    def save_caps(self, worker_id: str, caps_json: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO subgen_worker_state(worker_id, generation, caps_json, caps_saved_at) "
                "VALUES (?, 0, ?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET "
                "caps_json = excluded.caps_json, caps_saved_at = excluded.caps_saved_at",
                (worker_id, caps_json, time.time()),
            )

    def load_caps(self, worker_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT caps_json FROM subgen_worker_state WHERE worker_id = ?",
                (worker_id,),
            ).fetchone()
        return row[0] if row else None

    def forget(self, worker_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM subgen_worker_state WHERE worker_id = ?",
                (worker_id,),
            )
