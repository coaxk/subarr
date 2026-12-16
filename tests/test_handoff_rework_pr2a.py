"""#674 / #679: rework of the multi-worker subgen hand-off (pr2a).

Edge cases covered:
- a job with its subtitle already on disk is FINISHED and never handed off,
  held or dropped, whatever the worker state, policy or hand-off count;
- a stale sidecar does not count, the mtime slack boundary does, a fresh
  sibling does, NULL submitted_at ignores mtime, a missing media file or a
  non-sibling .srt does not count, a folder job is still LOST first;
- an apply error propagates to the caller and leaves the row unchanged;
- a second loss is applied in one transaction: pending row dropped, open
  ledger rows closed no_output, ok scan results orphaned (incl. the #287
  later-scan lookup), closed rows and other paths untouched, and a fault in
  the scan step rolls everything back;
- the feeder drops a FINISHED row without touching the ledger, logs it, and
  keeps a row when the FINISHED decision was preceded by a move;
- restart reconcile excludes FINISHED paths and paths whose resolve_loss
  raised from mark_orphaned_before, while plain ok results are still
  orphaned;
- worker_gone catches a per-job apply error with a warning and counts only
  moved rows;
- the single-worker feeder sweep is unchanged and never calls the arbiter.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path

import pytest
from pool_helpers import make_pool, ok_handler
from test_completion_watcher_workers import _plant, _row, _watcher
from test_orphan_sweep_workers import _coordinator as _sweep_coordinator
from test_orphan_sweep_workers import (
    _db_store_gens,
    _feeder,
    _make_scan,
    _pool,
    _restart_env,
    _SubmitRecorder,
)
from test_orphan_sweep_workers import _submit as _sweep_submit

from subarr import (
    completion_watcher,
    paths,
    pending_queue,
    provenance,
    scan_store,
    subgen_handoff,
    subgen_workers,
    worker_restart,
)
from subarr.migrate import run_migrations


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "handoff_rework.db"
    run_migrations(path)
    return path


@pytest.fixture
def pq(db: Path):
    store = pending_queue.PendingQueueStore(db)
    yield store
    store.close()


@pytest.fixture
def prov(db: Path):
    store = provenance.ProvenanceStore(db)
    yield store
    store.close()


@pytest.fixture
def scans(db: Path):
    store = scan_store.ScanStore(db)
    yield store
    store.close()


def _submit(store, path, *, worker="w2", generation=7, age=None):
    job = store.enqueue(path)
    store.mark_submitted(job.id, worker_id=worker, generation=generation)
    if age is not None:
        store._conn.execute(
            "UPDATE pending_queue SET submitted_at = ? WHERE id = ?",
            (time.time() - age, job.id),
        )
    return store.get(job.id)


def _exec(db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _worker(worker_id="w2", *, state="active", offline_policy="hand_off"):
    return subgen_workers.Worker(
        id=worker_id,
        name=worker_id,
        url=f"http://{worker_id}.test",
        state=state,
        offline_policy=offline_policy,
    )


class _FakeRegistry:
    def __init__(self, workers=()):
        self._by_id = {w.id: w for w in workers}

    def get(self, worker_id: str):
        if worker_id not in self._by_id:
            raise KeyError(worker_id)
        return self._by_id[worker_id]


class _FakePool:
    def __init__(self, multi: bool = True):
        self._multi = multi

    def multi(self) -> bool:
        return self._multi


def _coordinator(db, store, *, workers=(), multi=True):
    return subgen_handoff.HandoffCoordinator(
        db_path=db,
        pending=store,
        pool=_FakePool(multi),
        registry=_FakeRegistry(workers),
        generations=None,
    )


def _media(media_root: Path, rel: str, *, srt: str | None = None, mtime: int | None = None) -> Path:
    video = media_root / rel
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"x")
    if srt is not None:
        sidecar = video.parent / srt
        sidecar.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
        if mtime is not None:
            os.utime(sidecar, (mtime, mtime))
    return video


def _ok_scan(scans, paths_list, worker_id="w2"):
    scan = scans.create(paths_list, False, worker_id=worker_id)
    for result in scan.results:
        result.status = scan_store.PATH_STATUS_OK
    scans.save(scan)
    return scan


# ── resolve_loss / has_output_on_disk ──────────────────────────────


@pytest.mark.asyncio
async def test_finished_job_with_fresh_sidecar_is_not_touched(subarr_env, media_root, db, pq, prov, scans):
    path = "TV/Rework/finished.mkv"
    _media(media_root, path, srt="finished.en.srt")
    job = _submit(pq, path, worker="w2", generation=5, age=120)
    before = pq.get(job.id)
    scan = _ok_scan(scans, [path, "TV/Rework/other.mkv"])
    ledger = prov.record(canonical_path=path, scan_id=scan.id, worker_id="w2")
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(before) == "finished"

    assert pq.get(job.id) == before
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_SUBMITTED
    assert row.worker_id == "w2"
    assert row.handoff_count == 0
    assert _row(db, ledger) == (None, None)
    got = scans.get(scan.id)
    assert got.results[0].status == scan_store.PATH_STATUS_OK
    assert got.results[1].status == scan_store.PATH_STATUS_OK


@pytest.mark.parametrize(
    "state,policy,count",
    [
        ("paused", "hand_off", 0),
        ("active", "keep", 0),
        ("active", "hand_off", 1),
    ],
)
@pytest.mark.asyncio
async def test_finished_wins_over_hold_and_lost(
    subarr_env, media_root, db, pq, prov, scans, state, policy, count
):
    path = "TV/Rework/wins.mkv"
    _media(media_root, path, srt="wins.en.srt")
    job = _submit(pq, path, worker="w2", generation=5, age=120)
    _exec(db, "UPDATE pending_queue SET handoff_count = ? WHERE id = ?", (count, job.id))
    before = pq.get(job.id)
    scan = _ok_scan(scans, [path])
    ledger = prov.record(canonical_path=path, scan_id=scan.id, worker_id="w2")
    coord = _coordinator(db, pq, workers=[_worker("w2", state=state, offline_policy=policy)])

    assert await coord.resolve_loss(before) == "finished"

    assert pq.get(job.id) == before
    assert pq.get(job.id).status == pending_queue.STATUS_SUBMITTED
    assert pq.get(job.id).worker_id == "w2"
    assert pq.get(job.id).handoff_count == count
    assert _row(db, ledger) == (None, None)
    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_OK


@pytest.mark.asyncio
async def test_stale_sidecar_does_not_count(subarr_env, media_root, db, pq):
    path = "TV/Rework/stale.mkv"
    submitted_at = 1_700_000_000
    mtime = submitted_at - completion_watcher.SIDECAR_MTIME_SLACK_S - 10
    _media(media_root, path, srt="stale.en.srt", mtime=mtime)
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (submitted_at, job.id))
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(pq.get(job.id)) == "hand_off"

    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handoff_count == 1
    assert row.handed_off_from == "w2"


@pytest.mark.asyncio
async def test_sidecar_at_mtime_slack_boundary_counts(subarr_env, media_root, db, pq):
    path = "TV/Rework/boundary.mkv"
    submitted_at = 1_700_000_000
    mtime = submitted_at - completion_watcher.SIDECAR_MTIME_SLACK_S
    _media(media_root, path, srt="boundary.en.srt", mtime=mtime)
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (submitted_at, job.id))
    before = pq.get(job.id)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(before) == "finished"
    assert pq.get(job.id) == before


@pytest.mark.asyncio
async def test_stale_sidecar_plus_fresh_sibling_is_finished(subarr_env, media_root, db, pq):
    path = "TV/Rework/mixed.mkv"
    submitted_at = 1_700_000_000
    video = media_root / path
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"x")
    stale_mtime = submitted_at - 10_000
    stale = video.parent / "mixed.en.srt"
    stale.write_text("old\n")
    os.utime(stale, (stale_mtime, stale_mtime))
    fresh = video.parent / "mixed.subgen.large-v3.eng.srt"
    fresh.write_text("new\n")
    os.utime(fresh, (submitted_at, submitted_at))
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (submitted_at, job.id))
    before = pq.get(job.id)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(before) == "finished"
    assert pq.get(job.id) == before


@pytest.mark.asyncio
async def test_null_submitted_at_and_sidecar_presence(subarr_env, media_root, db, pq):
    old_path = "TV/Rework/null-old.mkv"
    _media(media_root, old_path, srt="null-old.en.srt", mtime=1_000_000)
    job_old = _submit(pq, old_path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET submitted_at = NULL WHERE id = ?", (job_old.id,))
    before_old = pq.get(job_old.id)

    none_path = "TV/Rework/null-none.mkv"
    _media(media_root, none_path)
    job_none = _submit(pq, none_path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET submitted_at = NULL WHERE id = ?", (job_none.id,))

    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(before_old) == "finished"
    assert pq.get(job_old.id) == before_old

    assert await coord.resolve_loss(pq.get(job_none.id)) == "hand_off"
    assert pq.get(job_none.id).status == pending_queue.STATUS_PENDING
    assert pq.get(job_none.id).handoff_count == 1


@pytest.mark.asyncio
async def test_missing_media_file_is_not_finished(subarr_env, media_root, db, pq):
    path = "TV/Rework/missing.mkv"
    sidecar = media_root / "TV" / "Rework" / "missing.en.srt"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("1\n")
    job = _submit(pq, path, worker="w2", generation=5, age=120)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(pq.get(job.id)) == "hand_off"
    assert pq.get(job.id).status == pending_queue.STATUS_PENDING
    assert pq.get(job.id).handoff_count == 1


@pytest.mark.asyncio
async def test_fresh_srt_that_is_not_a_sibling_does_not_count(subarr_env, media_root, db, pq):
    path = "TV/Rework/sib/a.mkv"
    _media(media_root, path)
    not_sibling = media_root / "TV" / "Rework" / "sib" / "ab.en.srt"
    not_sibling.write_text("1\n")
    job = _submit(pq, path, worker="w2", generation=5, age=120)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(pq.get(job.id)) == "hand_off"
    assert pq.get(job.id).status == pending_queue.STATUS_PENDING
    assert pq.get(job.id).handoff_count == 1


@pytest.mark.asyncio
async def test_srt_sidecar_names_os_error_is_not_finished(subarr_env, media_root, db, pq, monkeypatch):
    path = "TV/Rework/oserr.mkv"
    _media(media_root, path, srt="oserr.en.srt")
    job = _submit(pq, path, worker="w2", generation=5, age=120)
    before = pq.get(job.id)

    def boom(parent, stem):
        raise OSError("directory unreadable")

    monkeypatch.setattr(paths, "srt_sidecar_names", boom)

    assert subgen_handoff.has_output_on_disk(path, before.submitted_at) is False
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    assert await coord.resolve_loss(before) == "hand_off"
    assert pq.get(job.id).status == pending_queue.STATUS_PENDING
    assert pq.get(job.id).handoff_count == 1


@pytest.mark.asyncio
async def test_folder_job_with_fresh_sidecar_inside_is_still_lost(subarr_env, media_root, db, pq):
    folder = "TV/Rework/Folder"
    _media(media_root, f"{folder}/ep.mkv", srt="ep.en.srt")
    job = _submit(pq, folder, worker="w2", generation=5, age=120)
    before = pq.get(job.id)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    assert await coord.resolve_loss(before) == "lost"
    assert pq.get(job.id) == before


# ── apply_lost / second loss ───────────────────────────────────────


@pytest.mark.asyncio
async def test_second_loss_drops_row_and_orphans_scan(db, pq, prov, scans):
    path = "TV/Rework/lost.mkv"
    other = "TV/Rework/other.mkv"
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = _ok_scan(scans, [path, other])
    old_id = prov.record(canonical_path=path, scan_id="old-scan")
    prov.mark_completed(old_id, when=123.0, outcome="written")
    open_id = prov.record(canonical_path=path, scan_id=scan.id)

    coord = _coordinator(db, pq, workers=[_worker("w2")])
    assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    assert pq.get(job.id) is None
    completed, outcome = _row(db, open_id)
    assert completed is not None
    assert outcome == "no_output"
    got = scans.get(scan.id)
    assert got.results[0].status == scan_store.PATH_STATUS_ORPHANED
    assert got.results[0].error == scan_store.ORPHANED_RESTART_ERROR
    assert got.results[1].status == scan_store.PATH_STATUS_OK
    old_completed, old_outcome = _row(db, old_id)
    assert old_completed == 123.0
    assert old_outcome == "written"


@pytest.mark.parametrize(
    "state,count",
    [
        ("disabled", 2),
        (None, 1),
    ],
)
@pytest.mark.asyncio
async def test_second_loss_disabled_or_missing_worker(db, pq, prov, scans, state, count):
    path = "TV/Rework/disabled.mkv"
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = ? WHERE id = ?", (count, job.id))
    scan = _ok_scan(scans, [path])
    ledger = prov.record(canonical_path=path, scan_id=scan.id)
    workers = [_worker("w2", state=state)] if state is not None else []

    coord = _coordinator(db, pq, workers=workers)
    assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    assert pq.get(job.id) is None
    completed, outcome = _row(db, ledger)
    assert completed is not None
    assert outcome == "no_output"
    got = scans.get(scan.id)
    assert got.results[0].status == scan_store.PATH_STATUS_ORPHANED
    assert got.results[0].error == scan_store.ORPHANED_RESTART_ERROR


@pytest.mark.asyncio
async def test_second_loss_without_ledger_row_leaves_scan_ok(db, pq, scans):
    path = "TV/Rework/noledger.mkv"
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = _ok_scan(scans, [path])
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    assert pq.get(job.id) is None
    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_OK


def test_apply_lost_guards_and_primary_null_owner(db, pq, prov):
    pending_job = pq.enqueue("TV/Rework/pending.mkv")
    before_pending = pq.get(pending_job.id)
    assert subgen_handoff.apply_lost(db, pending_job.id, "w2") is False
    assert pq.get(pending_job.id) == before_pending

    wrong = _submit(pq, "TV/Rework/wrong.mkv", worker="w2", generation=5)
    before_wrong = pq.get(wrong.id)
    ledger = prov.record(canonical_path="TV/Rework/wrong.mkv", scan_id=None)
    assert subgen_handoff.apply_lost(db, wrong.id, "w3") is False
    assert pq.get(wrong.id) == before_wrong
    assert _row(db, ledger) == (None, None)

    assert subgen_handoff.apply_lost(db, "no-such-job", "w2") is False

    primary = _submit(pq, "TV/Rework/primary.mkv", worker=None, generation=5)
    assert subgen_handoff.apply_lost(db, primary.id, "primary") is True
    assert pq.get(primary.id) is None


@pytest.mark.asyncio
async def test_second_loss_is_one_transaction(db, pq, prov, scans):
    path = "TV/Rework/badjson.mkv"
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = _ok_scan(scans, [path])
    ledger = prov.record(canonical_path=path, scan_id=scan.id)
    _exec(db, "UPDATE scans SET results_json = 'not json' WHERE id = ?", (scan.id,))
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    with pytest.raises(json.JSONDecodeError):
        await coord.resolve_loss(pq.get(job.id))

    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_SUBMITTED
    assert _row(db, ledger) == (None, None)


@pytest.mark.asyncio
async def test_second_loss_is_held_back_by_provenance_cooldown(db, pq, prov, scans):
    path = "TV/Rework/cooldown.mkv"
    t0 = time.time() - 10
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = _ok_scan(scans, [path])
    ledger = prov.record(canonical_path=path, scan_id=scan.id)
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    check = provenance.ProvenanceStore(db)
    try:
        assert path in check.no_output_paths_since(t0)
        completed, outcome = _row(db, ledger)
        assert completed is not None
        assert outcome == "no_output"
    finally:
        check.close()


@pytest.mark.asyncio
async def test_second_loss_warning_names_job_and_path(db, pq, caplog):
    path = "TV/Rework/warn.mkv"
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    with caplog.at_level(logging.WARNING):
        assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    assert any(
        r.levelno == logging.WARNING and job.id in r.getMessage() and path in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_second_loss_orphans_later_scan_not_older_scan(db, pq, prov, scans):
    path = "TV/Rework/two.mkv"
    old_scan = _ok_scan(scans, [path])
    _exec(db, "UPDATE scans SET created_at = 1.0 WHERE id = ?", (old_scan.id,))
    ledger_scan = _ok_scan(scans, [path])
    ledger = prov.record(canonical_path=path, scan_id=ledger_scan.id)
    _exec(db, "UPDATE subs_generated SET queued_at = 100.0 WHERE id = ?", (ledger,))
    later = _ok_scan(scans, [path])
    job = _submit(pq, path, worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    assert await coord.resolve_loss(pq.get(job.id)) == "lost"

    assert scans.get(later.id).results[0].status == scan_store.PATH_STATUS_ORPHANED
    assert scans.get(later.id).results[0].error == scan_store.ORPHANED_RESTART_ERROR
    assert scans.get(old_scan.id).results[0].status == scan_store.PATH_STATUS_OK


# ── apply errors ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_loss_propagates_apply_handoff_error(db, pq, monkeypatch):
    job = _submit(pq, "TV/Rework/err-handoff.mkv", worker="w2", generation=5)
    before = pq.get(job.id)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(subgen_handoff, "apply_handoff", boom)
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await coord.resolve_loss(before)
    assert pq.get(job.id) == before


@pytest.mark.asyncio
async def test_resolve_loss_propagates_apply_lost_error(db, pq, monkeypatch):
    job = _submit(pq, "TV/Rework/err-lost.mkv", worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    before = pq.get(job.id)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(subgen_handoff, "apply_lost", boom)
    coord = _coordinator(db, pq, workers=[_worker("w2")])

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await coord.resolve_loss(before)
    assert pq.get(job.id) == before


@pytest.mark.asyncio
async def test_resolve_loss_after_restore_hands_off_with_count_one(db, pq, monkeypatch):
    job = _submit(pq, "TV/Rework/restore.mkv", worker="w2", generation=5)
    real = subgen_handoff.apply_handoff

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(subgen_handoff, "apply_handoff", boom)
    coord = _coordinator(db, pq, workers=[_worker("w2")])
    with pytest.raises(RuntimeError):
        await coord.resolve_loss(job)
    assert pq.get(job.id).handoff_count == 0

    monkeypatch.setattr(subgen_handoff, "apply_handoff", real)
    assert await coord.resolve_loss(pq.get(job.id)) == "hand_off"
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    assert row.handoff_count == 1


# ── feeder (multi pool) ────────────────────────────────────────────


def _probe_a(media_root, tmp_path, name):
    (media_root / "TV").mkdir(parents=True, exist_ok=True)
    (media_root / "TV" / "a.mkv").write_bytes(b"x")
    db, store, gens = _db_store_gens(tmp_path, name)
    job = _sweep_submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=120)
    prov = provenance.ProvenanceStore(db)
    lid = prov.record(
        canonical_path="TV/a.mkv",
        scan_id=None,
        source="subgenscan",
        worker_id="w2",
        submitted_generation=gens.get("w2"),
    )
    (media_root / "TV" / "a.en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
    gens.bump("w2")
    pool = _pool()
    coord = _sweep_coordinator(db, store, pool, gens)
    sub = _SubmitRecorder()
    feeder = _feeder(store, pool, sub, generations=gens, coordinator=coord, target=2)
    return db, store, gens, job, prov, lid, pool, sub, feeder


@pytest.mark.asyncio
async def test_feeder_drops_finished_job_after_generation_bump(subarr_env, media_root, tmp_path):
    db, store, gens, job, prov, lid, pool, sub, feeder = _probe_a(media_root, tmp_path, "sidecar.db")
    try:
        await feeder.tick()

        assert store.get(job.id) is None
        assert sub.jobs == []
        assert _row(db, lid) == (None, None)
    finally:
        await pool.aclose()
        prov.close()
        gens.close()
        store.close()


@pytest.mark.asyncio
async def test_watcher_closes_finished_job_ledger_as_written(subarr_env, media_root, tmp_path):
    db, store, gens, job, prov, lid, pool, _sub, feeder = _probe_a(media_root, tmp_path, "sidecar-w.db")
    try:
        await feeder.tick()
        assert store.get(job.id) is None
        assert _row(db, lid) == (None, None)

        watcher = _watcher(prov, pool, generations=gens)
        await watcher._pass_pending()

        completed, outcome = _row(db, lid)
        assert completed is not None
        assert outcome == "written"
    finally:
        await pool.aclose()
        prov.close()
        gens.close()
        store.close()


@pytest.mark.asyncio
async def test_feeder_lost_again_orphans_scan_and_watcher_changes_nothing(subarr_env, tmp_path):
    _plant("TV/a.mkv", srt=False)
    db, store, gens = _db_store_gens(tmp_path, "lost.db")
    scans = scan_store.ScanStore(db)
    scan = scans.create(["TV/a.mkv"], reverse=False, worker_id="w2")
    r = scan.results[0]
    r.status = "ok"
    scans.save(scan)
    job = _sweep_submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=120)
    store._conn.execute("UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    prov = provenance.ProvenanceStore(db)
    lid = prov.record(
        canonical_path="TV/a.mkv",
        scan_id=scan.id,
        source="subgenscan",
        worker_id="w2",
        submitted_generation=gens.get("w2"),
    )
    prov._conn.execute("UPDATE subs_generated SET queued_at = queued_at - 600 WHERE id = ?", (lid,))
    gens.bump("w2")
    pool = _pool()
    coord = _sweep_coordinator(db, store, pool, gens)
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord, target=0)
    try:
        await feeder.tick()

        assert store.get(job.id) is None
        result = scans.get(scan.id).results[0]
        assert result.status == scan_store.PATH_STATUS_ORPHANED
        assert result.error == scan_store.ORPHANED_RESTART_ERROR
        completed, outcome = _row(db, lid)
        assert completed is not None
        assert outcome == "no_output"

        watcher = _watcher(prov, pool, generations=gens)
        for _ in range(3):
            await watcher._pass_pending()

        result = scans.get(scan.id).results[0]
        assert result.status == scan_store.PATH_STATUS_ORPHANED
        assert result.error == scan_store.ORPHANED_RESTART_ERROR
        assert _row(db, lid) == (completed, outcome)
    finally:
        await pool.aclose()
        prov.close()
        gens.close()
        store.close()
        scans.close()


@pytest.mark.asyncio
async def test_feeder_apply_handoff_error_leaves_row_for_next_tick(subarr_env, tmp_path, monkeypatch):
    db, store, gens = _db_store_gens(tmp_path, "feeder-raise.db")
    job = _sweep_submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")
    pool = _pool()
    coord = _sweep_coordinator(db, store, pool, gens)
    sub = _SubmitRecorder()
    feeder = _feeder(store, pool, sub, generations=gens, coordinator=coord, target=0)
    real = subgen_handoff.apply_handoff
    calls = []

    def boom(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(subgen_handoff, "apply_handoff", boom)
    try:
        assert await feeder.tick() == 0
        row = store.get(job.id)
        assert row is not None
        assert row.status == pending_queue.STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert row.handoff_count == 0
        assert sub.jobs == []
        assert calls

        monkeypatch.setattr(subgen_handoff, "apply_handoff", real)
        await feeder.tick()
        row = store.get(job.id)
        assert row.status == pending_queue.STATUS_PENDING
        assert row.handed_off_from == "w2"
        assert row.handoff_count == 1
    finally:
        await pool.aclose()
        gens.close()
        store.close()


@pytest.mark.asyncio
async def test_feeder_finished_decision_removes_row_and_logs(subarr_env, tmp_path, caplog):
    _db, store, gens = _db_store_gens(tmp_path, "finished-fake.db")
    job = _sweep_submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")

    class _FinishedCoord:
        async def resolve_loss(self, job):
            return subgen_handoff.FINISHED

    pool = _pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=_FinishedCoord(), target=0)
    try:
        with caplog.at_level(logging.INFO):
            await feeder.tick()

        assert store.get(job.id) is None
        expected = f"queue-feeder: job {job.id} finished on worker w2 (subtitle on disk), row dropped"
        assert any(r.getMessage() == expected for r in caplog.records)
    finally:
        await pool.aclose()
        gens.close()
        store.close()


@pytest.mark.asyncio
async def test_feeder_finished_decision_after_move_does_not_delete_row(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "finished-moved.db")
    job = _sweep_submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")

    class _MovesThenFinished:
        async def resolve_loss(self, job):
            subgen_handoff.apply_handoff(db, job.id, "w2", count=True)
            return subgen_handoff.FINISHED

    pool = _pool()
    feeder = _feeder(
        store, pool, _SubmitRecorder(), generations=gens, coordinator=_MovesThenFinished(), target=0
    )
    try:
        await feeder.tick()

        row = store.get(job.id)
        assert row is not None
        assert row.status == pending_queue.STATUS_PENDING
        assert row.handed_off_from == "w2"
    finally:
        await pool.aclose()
        gens.close()
        store.close()


# ── restart reconcile ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restart_reconcile_finished_handoff_lost_and_orphan(subarr_env, media_root, tmp_path):
    db, pending, scans, prov = _restart_env(tmp_path, "rework26.db")
    pool = _pool()
    coord = _sweep_coordinator(db, pending, pool)
    detected = time.time()
    path_a = "TV/Rework/a.mkv"
    path_b = "TV/Rework/b.mkv"
    path_c = "TV/Rework/c.mkv"
    path_d = "TV/Rework/d.mkv"
    _plant(path_a, srt=True)
    scan = _make_scan(
        scans,
        detected - 100,
        [
            (path_a, scan_store.PATH_STATUS_OK, "w2"),
            (path_b, scan_store.PATH_STATUS_OK, "w2"),
            (path_c, scan_store.PATH_STATUS_OK, "w2"),
            (path_d, scan_store.PATH_STATUS_OK, "w2"),
        ],
    )
    job_a = pending.enqueue(path_a, source="gaps")
    pending.mark_submitted(job_a.id, worker_id="w2", generation=0)
    job_b = pending.enqueue(path_b, source="gaps")
    pending.mark_submitted(job_b.id, worker_id="w2", generation=0)
    job_c = pending.enqueue(path_c, source="gaps")
    pending.mark_submitted(job_c.id, worker_id="w2", generation=0)
    pending._conn.execute("UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job_c.id,))
    ledger_a = prov.record(canonical_path=path_a, scan_id=scan.id, worker_id="w2")
    prov.record(canonical_path=path_b, scan_id=scan.id, worker_id="w2")
    ledger_c = prov.record(canonical_path=path_c, scan_id=scan.id, worker_id="w2")

    try:
        n = await worker_restart.reconcile_worker_restart(
            worker_id="w2",
            detected_at=detected,
            subgen=pool,
            scans=scans,
            provenance=prov,
            pending=pending,
            coordinator=coord,
        )

        assert pending.get(job_a.id) is None
        assert pending.get(job_b.id).status == pending_queue.STATUS_PENDING
        assert pending.get(job_b.id).handed_off_from == "w2"
        assert pending.get(job_c.id) is None
        results = {r.path: r for r in scans.get(scan.id).results}
        assert results[path_a].status == scan_store.PATH_STATUS_OK
        assert results[path_b].status == scan_store.PATH_STATUS_HANDED_OFF
        assert results[path_c].status == scan_store.PATH_STATUS_ORPHANED
        assert results[path_d].status == scan_store.PATH_STATUS_ORPHANED
        assert _row(db, ledger_a) == (None, None)
        completed, outcome = _row(db, ledger_c)
        assert completed is not None
        assert outcome == "no_output"
        assert n == 1
    finally:
        await pool.aclose()
        prov.close()
        scans.close()
        pending.close()


@pytest.mark.asyncio
async def test_restart_reconcile_resolve_loss_error_excludes_only_that_path(
    subarr_env, tmp_path, monkeypatch
):
    db, pending, scans, prov = _restart_env(tmp_path, "rework27.db")
    pool = _pool()
    coord = _sweep_coordinator(db, pending, pool)
    detected = time.time()
    path_e = "TV/Rework/e.mkv"
    path_f = "TV/Rework/f.mkv"
    scan = _make_scan(
        scans,
        detected - 100,
        [
            (path_e, scan_store.PATH_STATUS_OK, "w2"),
            (path_f, scan_store.PATH_STATUS_OK, "w2"),
        ],
    )
    job_e = pending.enqueue(path_e, source="gaps")
    pending.mark_submitted(job_e.id, worker_id="w2", generation=0)
    job_f = pending.enqueue(path_f, source="gaps")
    pending.mark_submitted(job_f.id, worker_id="w2", generation=0)
    prov.record(canonical_path=path_e, scan_id=scan.id, worker_id="w2")
    prov.record(canonical_path=path_f, scan_id=scan.id, worker_id="w2")

    original = coord.resolve_loss

    async def flaky(job):
        if job.id == job_e.id:
            raise RuntimeError("boom")
        return await original(job)

    monkeypatch.setattr(coord, "resolve_loss", flaky)
    try:
        await worker_restart.reconcile_worker_restart(
            worker_id="w2",
            detected_at=detected,
            subgen=pool,
            scans=scans,
            provenance=prov,
            pending=pending,
            coordinator=coord,
        )

        row_e = pending.get(job_e.id)
        assert row_e is not None
        assert row_e.status == pending_queue.STATUS_SUBMITTED
        row_f = pending.get(job_f.id)
        assert row_f.status == pending_queue.STATUS_PENDING
        assert row_f.handed_off_from == "w2"
        results = {r.path: r for r in scans.get(scan.id).results}
        assert results[path_e].status == scan_store.PATH_STATUS_OK
        assert results[path_f].status == scan_store.PATH_STATUS_HANDED_OFF
    finally:
        await pool.aclose()
        prov.close()
        scans.close()
        pending.close()


# ── worker_gone ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_worker_gone_finished_count_and_raising_jobs(subarr_env, db, pq, prov, caplog, monkeypatch):
    _plant("TV/Rework/gone-finished.mkv", srt=True)
    finished = _submit(pq, "TV/Rework/gone-finished.mkv", worker="w2", generation=5, age=120)
    before_finished = pq.get(finished.id)
    count0 = _submit(pq, "TV/Rework/gone-count0.mkv", worker="w2", generation=5, age=120)
    count1 = _submit(pq, "TV/Rework/gone-count1.mkv", worker="w2", generation=5, age=120)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (count1.id,))
    ledger = prov.record(canonical_path="TV/Rework/gone-count1.mkv", scan_id=None)
    raising = _submit(pq, "TV/Rework/gone-raising.mkv", worker="w2", generation=5, age=120)
    before_raising = pq.get(raising.id)

    real = subgen_handoff.apply_handoff

    def flaky(db_path, job_id, from_worker, **kwargs):
        if job_id == raising.id:
            raise sqlite3.OperationalError("database is locked")
        return real(db_path, job_id, from_worker, **kwargs)

    monkeypatch.setattr(subgen_handoff, "apply_handoff", flaky)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    with caplog.at_level(logging.WARNING):
        moved = await coord.worker_gone("w2")

    assert moved == 1
    assert pq.get(finished.id) == before_finished
    assert pq.get(finished.id).status == pending_queue.STATUS_SUBMITTED
    row0 = pq.get(count0.id)
    assert row0.status == pending_queue.STATUS_PENDING
    assert row0.handed_off_from == "w2"
    assert row0.handoff_count == 1
    assert pq.get(count1.id) is None
    completed, outcome = _row(db, ledger)
    assert completed is not None
    assert outcome == "no_output"
    assert pq.get(raising.id) == before_raising
    assert any(
        r.levelno == logging.WARNING
        and raising.id in r.getMessage()
        and "subgen hand-off failed for job" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_single_worker_sweeps_finished_job_without_calling_coordinator(
    subarr_env, media_root, tmp_path
):
    _plant("TV/Rework/single.mkv", srt=True)
    _db, store, gens = _db_store_gens(tmp_path, "single-rework.db")
    job = _sweep_submit(store, "TV/Rework/single.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")
    worker = subgen_workers.Worker("w2", "w2", "http://w2:9000", level=1)
    empty_queue = {"queued": [], "processing": [], "queued_count": 0, "processing_count": 0}
    pool, _requests = make_pool({"w2": (worker, ok_handler(queue=empty_queue))})

    class _SpyCoordinator:
        def __init__(self):
            self.calls = []

        async def resolve_loss(self, job):
            self.calls.append(job.id)
            return subgen_handoff.LOST

    spy = _SpyCoordinator()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=spy, target=0)
    try:
        assert pool.multi() is False
        await feeder.tick()

        assert store.get(job.id) is None
        assert spy.calls == []
    finally:
        await pool.aclose()
        gens.close()
        store.close()
