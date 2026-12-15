"""#674 / #679: migration 036 adds the multi-worker columns and state table."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from subarr.migrate import MigrationRunner, run_migrations

MIGRATIONS_DIR = Path(__file__).parent.parent / "src" / "subarr" / "migrations"


def test_036_adds_columns_with_defaults(tmp_path: Path):
    db = tmp_path / "subarr.db"
    era = tmp_path / "migrations_035"
    era.mkdir()
    for f in MIGRATIONS_DIR.glob("*.sql"):
        if int(f.stem.split("_", 1)[0]) <= 35:
            shutil.copy(f, era / f.name)
    MigrationRunner(db, era).run()

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO pending_queue (id, canonical_path, position, priority, status, source, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("p1", "/m/a.mkv", 0.0, 0, "pending", "manual", 1.0),
    )
    conn.execute(
        "INSERT INTO subs_generated (canonical_path, source, queued_at) VALUES (?, ?, ?)",
        ("/m/a.mkv", "subgenscan", 1.0),
    )
    conn.commit()
    conn.close()

    run_migrations(db)

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    pending = conn.execute("SELECT * FROM pending_queue WHERE id = ?", ("p1",)).fetchone()
    assert pending["handoff_count"] == 0
    assert pending["worker_id"] is None
    assert pending["handed_off_from"] is None
    assert pending["submitted_generation"] is None
    ledger = conn.execute("SELECT * FROM subs_generated WHERE canonical_path = ?", ("/m/a.mkv",)).fetchone()
    assert ledger["worker_id"] is None
    assert ledger["submitted_generation"] is None
    conn.close()


def test_036_is_idempotent(tmp_path: Path):
    db = tmp_path / "subarr.db"
    run_migrations(db)
    run_migrations(db)
    conn = sqlite3.connect(str(db))
    n = conn.execute("SELECT COUNT(*) FROM schema_versions WHERE version = 36").fetchone()[0]
    conn.close()
    assert n == 1


def test_036_creates_worker_state_table(tmp_path: Path):
    db = tmp_path / "subarr.db"
    run_migrations(db)
    conn = sqlite3.connect(str(db))
    names = [r[1] for r in conn.execute("PRAGMA table_info(subgen_worker_state)").fetchall()]
    conn.close()
    assert names == ["worker_id", "generation", "caps_json", "caps_saved_at"]
