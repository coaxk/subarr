"""#674 / #679: new worker/generation columns plumbed through the stores."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from subarr.migrate import run_migrations
from subarr.pending_queue import PendingQueueStore
from subarr.provenance import OUTCOME_HANDED_OFF, ProvenanceStore
from subarr.scan_store import PATH_STATUS_HANDED_OFF, PathResult, ScanStore


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "w.db"
    run_migrations(path)
    return path


def test_pending_job_defaults_and_roundtrip(db: Path):
    store = PendingQueueStore(db)
    job = store.enqueue("/m/a.mkv", source="manual")
    got = store.get(job.id)
    assert got.worker_id is None
    assert got.handoff_count == 0
    assert got.handed_off_from is None
    assert got.submitted_generation is None
    store.close()


def test_mark_submitted_records_worker_and_generation(db: Path):
    store = PendingQueueStore(db)
    job = store.enqueue("/m/a.mkv", source="manual")
    assert store.mark_submitted(job.id, worker_id="w2", generation=7) is True
    got = store.get(job.id)
    assert got.status == "submitted"
    assert got.worker_id == "w2"
    assert got.submitted_generation == 7
    store.close()


def test_mark_submitted_legacy_call_leaves_worker_null(db: Path):
    store = PendingQueueStore(db)
    job = store.enqueue("/m/a.mkv", source="manual")
    assert store.mark_submitted(job.id) is True
    got = store.get(job.id)
    assert got.status == "submitted"
    assert got.worker_id is None
    assert got.submitted_generation is None
    store.close()


def test_mark_submitted_unknown_id_returns_false(db: Path):
    store = PendingQueueStore(db)
    assert store.mark_submitted("missing") is False
    store.close()


def test_pending_to_dict_has_new_keys(db: Path):
    store = PendingQueueStore(db)
    job = store.enqueue("/m/a.mkv", source="manual")
    d = job.to_dict()
    assert {"worker_id", "handoff_count", "handed_off_from", "submitted_generation"} <= set(d)
    store.close()


def test_ledger_record_stores_worker_and_generation(db: Path):
    store = ProvenanceStore(db)
    store.record(canonical_path="/m/a.mkv", scan_id="s1", worker_id="w2", submitted_generation=3)
    entry = store.query_by_path("/m/a.mkv")[0]
    assert entry.worker_id == "w2"
    assert entry.submitted_generation == 3
    store.close()


def test_ledger_record_dedup_keeps_first_worker(db: Path):
    store = ProvenanceStore(db)
    first = store.record(canonical_path="/m/a.mkv", scan_id="s1", worker_id="w2")
    second = store.record(canonical_path="/m/a.mkv", scan_id="s2", worker_id="w3")
    assert second == first
    entry = store.query_by_path("/m/a.mkv")[0]
    assert entry.worker_id == "w2"
    store.close()


def test_every_ledger_select_returns_new_fields(db: Path):
    # Stored values must come back through every reader: a SELECT that drops the
    # two columns would leave the dataclass defaults (None) and must fail here.
    store = ProvenanceStore(db)
    open_id = store.record(canonical_path="/m/open.mkv", scan_id="s1", worker_id="w2", submitted_generation=3)
    no_out_id = store.record(
        canonical_path="/m/noout.mkv", scan_id="s1", worker_id="w3", submitted_generation=4
    )
    store.mark_completed(no_out_id, outcome="no_output")
    bazarr_id = store.record(
        canonical_path="/m/bazarr.mkv", scan_id="s1", series_id=12, worker_id="w4", submitted_generation=5
    )
    store.mark_completed(bazarr_id, outcome="written")
    legacy_id = store.record(canonical_path="/m/legacy.mkv", scan_id="s1")

    pending = {e.id: e for e in store.pending()}
    assert set(pending) == {open_id, legacy_id}
    assert (pending[open_id].worker_id, pending[open_id].submitted_generation) == ("w2", 3)
    assert (pending[legacy_id].worker_id, pending[legacy_id].submitted_generation) == (None, None)

    by_path = store.query_by_path("/m/open.mkv")
    assert (by_path[0].worker_id, by_path[0].submitted_generation) == ("w2", 3)

    recent = {e.id: (e.worker_id, e.submitted_generation) for e in store.recent()}
    assert recent[open_id] == ("w2", 3)
    assert recent[no_out_id] == ("w3", 4)
    assert recent[legacy_id] == (None, None)

    no_output = store.no_output_entries_since(0)
    assert [(e.id, e.worker_id, e.submitted_generation) for e in no_output] == [(no_out_id, "w3", 4)]

    without_bazarr = store.completed_without_bazarr()
    assert [(e.id, e.worker_id, e.submitted_generation) for e in without_bazarr] == [(bazarr_id, "w4", 5)]
    store.close()


def test_pending_row_reads_every_new_column(db: Path):
    # Each new column is read from its own position: distinct values per column
    # catch an off-by-one index in _row.
    store = PendingQueueStore(db)
    job = store.enqueue("/m/a.mkv")
    store.mark_submitted(job.id, worker_id="w2", generation=9)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE pending_queue SET handoff_count = 1, handed_off_from = 'w5' WHERE id = ?",
        (job.id,),
    )
    conn.commit()
    conn.close()
    got = store.get(job.id)
    assert (got.worker_id, got.handoff_count, got.handed_off_from, got.submitted_generation) == (
        "w2",
        1,
        "w5",
        9,
    )
    store.close()


def test_pathresult_omits_worker_id_when_none():
    assert "worker_id" not in PathResult(path="a").to_dict()
    old = {
        "path": "a",
        "status": "pending",
        "subgen_status_code": None,
        "subgen_body": None,
        "error": None,
        "started_at": None,
        "finished_at": None,
    }
    assert PathResult.from_dict(old).worker_id is None
    assert PathResult(path="a", worker_id="w2").to_dict()["worker_id"] == "w2"


def test_scan_create_stamps_worker_id(db: Path):
    store = ScanStore(db)
    scan = store.create(["a", "b"], False, worker_id="w2")
    assert [r.worker_id for r in scan.results] == ["w2", "w2"]
    got = store.get(scan.id)
    assert [r.worker_id for r in got.results] == ["w2", "w2"]

    plain = store.create(["a"], False)
    conn = sqlite3.connect(str(db))
    raw = conn.execute("SELECT results_json FROM scans WHERE id = ?", (plain.id,)).fetchone()[0]
    conn.close()
    assert "worker_id" not in raw
    store.close()


def test_outcome_constants():
    assert OUTCOME_HANDED_OFF == "handed_off"
    assert PATH_STATUS_HANDED_OFF == "handed_off"
