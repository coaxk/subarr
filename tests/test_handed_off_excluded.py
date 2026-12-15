"""#674 / #679: a handed-off ledger row is NOT a finished transcription.

A job a dead subgen worker lost is closed with outcome 'handed_off' (and its
scan result entry gets status 'handed_off'), so every reader of closed ledger
rows must treat it as not completed. With no handed-off rows (every install
today) every reader's output stays exactly as it was.

Edge cases pinned here:
1. completed_paths_since: a handed_off path is excluded; an ordinary written
   row and an outcome-NULL row still count; a path with an older written row
   and a newer handed_off row IS still listed (its written row counts).
2. completed_without_bazarr: a handed_off row is not listed, the written one is.
3. no_output_paths_since: an older no_output row stays the latest completed
   attempt when a later handed_off row exists; a later written row still
   supersedes an older no_output row.
4. no_output_entries_since: unaffected — handed_off not returned, no_output is.
5. retime_tune.corpus_from_ledger: handed_off path absent, written path present.
6. home._stages_block written-back tile: count and top ignore handed_off rows.
7. home._activity_block: handed_off -> kind 'handed-off' (checked first, even
   with a bazarr trigger set); written-back / scanned / queued unchanged.
8. queue history: handed_off chip shape; counts keeps exactly its five keys
   and handed_off is not counted.
9. handed_off chip detail uses the entry's error text when set.
10. handed_off scan row dropped when the path has a newer attempt (retries
    counted) or a retry waiting in active_paths queued AFTER the scan.
11. ScanStore.mark_orphaned_before leaves a handed_off entry alone.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace

import pytest


def _exec(db, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def db(tmp_path):
    from subarr.migrate import run_migrations

    path = tmp_path / "handed_off.db"
    run_migrations(path)
    return path


@pytest.fixture
def prov(subarr_env, db):
    from subarr import provenance

    store = provenance.ProvenanceStore(db)
    yield store
    store.close()


@pytest.fixture
def scans(subarr_env, db):
    from subarr import scan_store

    store = scan_store.ScanStore(db)
    yield store
    store.close()


def _ledger(
    prov,
    db,
    path: str,
    *,
    completed_at: float,
    outcome: str | None,
    queued_at: float | None = None,
    series_id: int | None = None,
    bazarr_at: float | None = None,
) -> int:
    ledger_id = prov.record(canonical_path=path, scan_id=None, series_id=series_id)
    prov.mark_completed(ledger_id, when=completed_at, outcome=outcome)
    if bazarr_at is not None:
        prov.mark_bazarr_triggered(ledger_id, when=bazarr_at)
    if queued_at is not None:
        _exec(db, "UPDATE subs_generated SET queued_at = ? WHERE id = ?", (queued_at, ledger_id))
    return ledger_id


def _seed_scan(scans, db, *, created_at: float, entries):
    """entries: list of (path, status, error). Saved through the real ScanStore."""
    from subarr import scan_store

    scan = scans.create([path for path, _, _ in entries], reverse=False)
    scan.status = scan_store.SCAN_STATUS_DONE
    for r, (path, status, error) in zip(scan.results, entries):
        assert r.path == path
        r.status = status
        r.error = error
    scans.save(scan)
    _exec(db, "UPDATE scans SET created_at = ? WHERE id = ?", (created_at, scan.id))
    scan.created_at = created_at
    return scan


# ─── provenance readers ────────────────────────────────────────────────────


def test_completed_paths_since_excludes_handed_off(prov, db):
    _ledger(prov, db, "TV/A/ep.mkv", completed_at=200.0, outcome="handed_off", queued_at=190.0)
    _ledger(prov, db, "TV/B/ep.mkv", completed_at=200.0, outcome="written", queued_at=190.0)
    _ledger(prov, db, "TV/D/ep.mkv", completed_at=200.0, outcome=None, queued_at=190.0)
    # Older written row plus a newer handed_off row: the written row still counts.
    _ledger(prov, db, "TV/C/ep.mkv", completed_at=100.0, outcome="written", queued_at=90.0)
    _ledger(prov, db, "TV/C/ep.mkv", completed_at=200.0, outcome="handed_off", queued_at=190.0)

    assert prov.completed_paths_since(0.0) == {
        "TV/B/ep.mkv",
        "TV/C/ep.mkv",
        "TV/D/ep.mkv",
    }


def test_completed_without_bazarr_excludes_handed_off(prov, db):
    when = time.time() - 10.0
    _ledger(
        prov,
        db,
        "TV/A/ep.mkv",
        completed_at=when,
        outcome="handed_off",
        queued_at=when - 10.0,
        series_id=42,
    )
    _ledger(
        prov,
        db,
        "TV/B/ep.mkv",
        completed_at=when,
        outcome="written",
        queued_at=when - 10.0,
        series_id=42,
    )

    rows = prov.completed_without_bazarr(max_age_s=3600)

    assert [e.canonical_path for e in rows] == ["TV/B/ep.mkv"]


def test_no_output_paths_since_ignores_handed_off_even_as_latest(prov, db):
    # A: no_output at 100, handed_off at 200 -> still listed (no_output row is
    # the latest COMPLETED attempt once handed_off is ignored).
    _ledger(prov, db, "TV/A/ep.mkv", completed_at=100.0, outcome="no_output", queued_at=90.0)
    _ledger(prov, db, "TV/A/ep.mkv", completed_at=200.0, outcome="handed_off", queued_at=190.0)
    # B: no_output at 100 then written at 200 -> still superseded, not listed.
    _ledger(prov, db, "TV/B/ep.mkv", completed_at=100.0, outcome="no_output", queued_at=90.0)
    _ledger(prov, db, "TV/B/ep.mkv", completed_at=200.0, outcome="written", queued_at=190.0)

    assert prov.no_output_paths_since(0.0) == {"TV/A/ep.mkv"}


def test_no_output_entries_since_unaffected(prov, db):
    _ledger(prov, db, "TV/H/ep.mkv", completed_at=100.0, outcome="handed_off", queued_at=90.0)
    _ledger(prov, db, "TV/N/ep.mkv", completed_at=100.0, outcome="no_output", queued_at=90.0)

    rows = prov.no_output_entries_since(0.0)

    assert [e.canonical_path for e in rows] == ["TV/N/ep.mkv"]


# ─── retime corpus ─────────────────────────────────────────────────────────


def test_retime_corpus_excludes_handed_off(prov, db, tmp_path):
    from subarr.retime_tune import corpus_from_ledger

    srt = (
        "1\n00:00:00,000 --> 00:00:03,000\nHello there.\n\n"
        "2\n00:00:04,000 --> 00:00:07,000\nGeneral Kenobi.\n"
    )
    dirs = {}
    for name, outcome in (("A", "handed_off"), ("B", "written")):
        canon = f"TV/{name}/ep.mkv"
        d = tmp_path / name
        d.mkdir()
        (d / "ep.en.srt").write_text(srt, encoding="utf-8")
        dirs[canon] = d / "ep.mkv"
        _ledger(prov, db, canon, completed_at=150.0, outcome=outcome, queued_at=140.0)

    corpus = corpus_from_ledger(str(db), resolve=lambda canon: dirs.get(canon))

    assert [p for p, _ in corpus] == ["TV/B/ep.mkv"]


# ─── dashboard home blocks ─────────────────────────────────────────────────


def test_home_written_back_count_excludes_handed_off(prov, db):
    from subarr.routers import home

    # recent() orders by queued_at DESC, so make the handed_off row the newer one.
    _ledger(prov, db, "TV/W/ep.mkv", completed_at=150.0, outcome="written", queued_at=100.0)
    _ledger(prov, db, "TV/H/ep.mkv", completed_at=250.0, outcome="handed_off", queued_at=200.0)

    stages = asyncio.run(home._stages_block(SimpleNamespace(provenance=prov)))
    written = next(s for s in stages if s["id"] == "written")

    assert written["count"] == 1
    assert written["top"] == "/TV/W/ep.mkv"


def test_home_activity_kind_for_handed_off_row(prov, db):
    from subarr.routers import home

    _ledger(
        prov,
        db,
        "TV/HANDED/ep.mkv",
        completed_at=200.0,
        outcome="handed_off",
        queued_at=190.0,
        bazarr_at=210.0,  # checked FIRST: still handed-off, never written-back
    )
    _ledger(
        prov,
        db,
        "TV/WRITTEN/ep.mkv",
        completed_at=180.0,
        outcome="written",
        queued_at=170.0,
        bazarr_at=185.0,
    )
    _ledger(prov, db, "TV/SCANNED/ep.mkv", completed_at=160.0, outcome="written", queued_at=150.0)
    prov.record(canonical_path="TV/QUEUED/ep.mkv", scan_id=None)

    rows = home._activity_block(SimpleNamespace(provenance=prov), limit=10)

    kinds = {r["path"]: r["kind"] for r in rows}
    assert kinds == {
        "/TV/HANDED/ep.mkv": "handed-off",
        "/TV/WRITTEN/ep.mkv": "written-back",
        "/TV/SCANNED/ep.mkv": "scanned",
        "/TV/QUEUED/ep.mkv": "queued",
    }


# ─── queue history / chips / supersede ─────────────────────────────────────


def test_queue_history_shows_handed_off_chip_and_not_in_counts(scans, db):
    from subarr import scan_store
    from subarr.routers import queue as queue_router

    _seed_scan(
        scans,
        db,
        created_at=100.0,
        entries=[
            ("TV/H/ep.mkv", scan_store.PATH_STATUS_HANDED_OFF, None),
            ("TV/P/ep.mkv", scan_store.PATH_STATUS_PENDING, None),
        ],
    )

    history, counts = queue_router._build_history_view(
        scans.list_recent(since_epoch=0.0), set(), completed_paths=set()
    )

    by_path = {h["path"]: h for h in history}
    assert set(by_path) == {"TV/H/ep.mkv", "TV/P/ep.mkv"}  # reader must not drop everything
    assert by_path["TV/H/ep.mkv"]["outcome"] == {
        "category": "handed_off",
        "label": "handed off",
        "detail": ("taken off a subgen worker that went offline; the job went back to the pending queue"),
    }
    assert set(counts) == {"ok", "skipped", "error", "running", "orphaned"}
    assert counts == {"ok": 0, "skipped": 0, "error": 0, "running": 0, "orphaned": 0}


def test_handed_off_chip_detail_uses_error_when_set(scans, db):
    from subarr import scan_store
    from subarr.routers import queue as queue_router

    _seed_scan(
        scans,
        db,
        created_at=100.0,
        entries=[
            ("TV/H/ep.mkv", scan_store.PATH_STATUS_HANDED_OFF, "worker w2 went away mid-batch"),
            ("TV/O/ep.mkv", scan_store.PATH_STATUS_OK, None),
        ],
    )

    history, _ = queue_router._build_history_view(
        scans.list_recent(since_epoch=0.0),
        set(),
        completed_paths={"TV/O/ep.mkv"},
    )

    by_path = {h["path"]: h for h in history}
    assert by_path["TV/H/ep.mkv"]["outcome"] == {
        "category": "handed_off",
        "label": "handed off",
        "detail": "worker w2 went away mid-batch",
    }
    assert by_path["TV/O/ep.mkv"]["outcome"]["category"] == "ok"


def test_handed_off_scan_row_superseded_by_newer_attempt(scans, db):
    from subarr import scan_store
    from subarr.routers import queue as queue_router

    A = "TV/A/ep.mkv"
    B = "TV/B/ep.mkv"
    _seed_scan(
        scans,
        db,
        created_at=100.0,
        entries=[(A, scan_store.PATH_STATUS_HANDED_OFF, None)],
    )
    newer = _seed_scan(
        scans,
        db,
        created_at=200.0,
        entries=[
            (A, scan_store.PATH_STATUS_OK, None),
            (B, scan_store.PATH_STATUS_OK, None),
        ],
    )

    history, counts = queue_router._build_history_view(
        scans.list_recent(since_epoch=0.0), set(), completed_paths={A, B}
    )

    by_path = {h["path"]: h for h in history}
    assert set(by_path) == {A, B}
    assert all(h["scan_id"] == newer.id for h in history)
    assert by_path[A]["retries"] == 1
    assert by_path[A]["outcome"]["label"] == "completed"
    assert counts["ok"] == 2

    # No newer scan, but a retry waiting in active_paths queued AFTER the
    # handed-off scan drops the handed-off row just like an orphaned one.
    C = "TV/C/ep.mkv"
    D = "TV/D/ep.mkv"
    handed_off_scan = _seed_scan(
        scans,
        db,
        created_at=300.0,
        entries=[
            (C, scan_store.PATH_STATUS_HANDED_OFF, None),
            (D, scan_store.PATH_STATUS_ERROR, "boom"),
        ],
    )

    history2, counts2 = queue_router._build_history_view([handed_off_scan], set(), active_paths={C: 350.0})

    assert [h["path"] for h in history2] == [D]
    assert counts2 == {"ok": 0, "skipped": 0, "error": 1, "running": 0, "orphaned": 0}


def test_mark_orphaned_before_leaves_handed_off_alone(scans, db):
    from subarr import scan_store

    A = "TV/A/ep.mkv"
    B = "TV/B/ep.mkv"
    scan = _seed_scan(
        scans,
        db,
        created_at=50.0,
        entries=[
            (A, scan_store.PATH_STATUS_HANDED_OFF, None),
            (B, scan_store.PATH_STATUS_OK, None),
        ],
    )

    n = scans.mark_orphaned_before(100.0, completed_paths=set(), live_basenames=set())

    assert n == 1  # only the ok row is re-tagged; the handed-off row is not
    got = {r.path: r for r in scans.get(scan.id).results}
    assert got[A].status == scan_store.PATH_STATUS_HANDED_OFF
    assert got[A].error is None
    assert got[B].status == scan_store.PATH_STATUS_ORPHANED
