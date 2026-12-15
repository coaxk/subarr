"""#674 / #679: the lost-worker arbiter and the one-transaction hand-off.

Edge cases covered:
- decide_loss first-matching-row table, incl. unknown state/policy.
- apply_handoff resets the row and preserves every other field.
- ledger + scan rewrite: open rows only, ok->handed_off only, raw JSON key
  order and optional worker_id survive, closed ledger rows untouched.
- handoff without ledger/scan, NULL scan_id, scan row missing.
- one-transaction rollback for faults in both the ledger step and scan step.
- wrong owner, NULL-as-primary, non-submitted/unknown jobs are no-ops.
- count=False (user hand-off) does not increment; hold keeps worker/count.
- literal 'primary' hold, release_hold count preservation.
- submitted_for_worker / held_for filtering and ordering.
- is_arbitrated multi-worker + generation rules; folder jobs never handed off.
- registry state/policy decisions, already-moved row, apply error warning.
- worker_gone moves each eligible job once, skips count-1/folder/other-worker.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from subarr import (
    pending_queue,
    provenance,
    scan_store,
    subgen_generations,
    subgen_handoff,
    subgen_workers,
)
from subarr.migrate import run_migrations


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "handoff.db"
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


def _submit(store, path, *, worker="w2", generation=7, **kwargs):
    job = store.enqueue(path, **kwargs)
    store.mark_submitted(job.id, worker_id=worker, generation=generation)
    return store.get(job.id)


def _exec(db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _fetchone(db: Path, sql: str, params: tuple = ()):
    conn = sqlite3.connect(str(db))
    row = conn.execute(sql, params).fetchone()
    conn.close()
    return row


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
    def __init__(self, multi: bool):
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


# ── decide_loss ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "state,policy,count,want",
    [
        ("active", "hand_off", 0, "hand_off"),
        ("active", "hand_off", 1, "lost"),
        ("active", "keep", 0, "hold"),
        ("active", "keep", 1, "hold"),
        ("paused", "hand_off", 0, "hold"),
        ("paused", "keep", 3, "hold"),
        ("draining", "keep", 0, "hand_off"),
        ("draining", "hand_off", 1, "lost"),
        ("disabled", "hand_off", 0, "hand_off"),
        ("disabled", "keep", 0, "hand_off"),
        ("disabled", "keep", 2, "lost"),
        ("weird", "hand_off", 0, "hand_off"),
        ("active", "weird", 0, "hand_off"),
    ],
)
def test_decide_loss_table(state, policy, count, want):
    assert subgen_handoff.decide_loss(state=state, offline_policy=policy, handoff_count=count) == want


# ── apply_handoff ───────────────────────────────────────────────────


def test_apply_handoff_resets_row_keeps_everything_else(db, pq):
    job = pq.enqueue(
        "TV/Show/ep.mkv",
        source="manual",
        priority=2,
        ignore_forced=True,
        bypass_skip=True,
        task="translate",
        audio_language_override="ja",
        series_id=42,
        sonarr_episode_id=7,
        radarr_movie_id=9,
    )
    pq.mark_submitted(job.id, worker_id="w2", generation=7)
    before = pq.get(job.id)
    assert before.submitted_at is not None

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True

    after = pq.get(job.id)
    expected = dataclasses.replace(
        before,
        status=pending_queue.STATUS_PENDING,
        worker_id=None,
        handoff_count=1,
        handed_off_from="w2",
        submitted_generation=None,
    )
    assert after == expected
    assert after.status == pending_queue.STATUS_PENDING
    assert after.position == before.position
    assert after.priority == 2
    assert after.source == "manual"
    assert after.task == "translate"
    assert after.ignore_forced is True
    assert after.bypass_skip is True
    assert after.audio_language_override == "ja"
    assert after.created_at == before.created_at
    assert after.submitted_at == before.submitted_at
    assert (after.series_id, after.sonarr_episode_id, after.radarr_movie_id) == (42, 7, 9)


def test_apply_handoff_closes_ledger_and_marks_scan(db, pq, prov, scans):
    path = "TV/Show/ep.mkv"
    other = "TV/Show/other.mkv"
    job = _submit(pq, path, worker="w2", generation=7)

    old_id = prov.record(canonical_path=path, scan_id="old-scan")
    prov.mark_completed(old_id, when=123.0)

    scan = scans.create([path, other], False, worker_id="w2")
    scan.results[0].status = scan_store.PATH_STATUS_OK
    scan.results[1].status = scan_store.PATH_STATUS_OK
    scans.save(scan)
    open_id = prov.record(canonical_path=path, scan_id=scan.id)
    raw_before = json.loads(_fetchone(db, "SELECT results_json FROM scans WHERE id = ?", (scan.id,))[0])

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True

    open_completed, open_outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (open_id,)
    )
    assert open_completed is not None
    assert open_outcome == "handed_off"

    old_completed, old_outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (old_id,)
    )
    assert old_completed == 123.0
    assert old_outcome is None

    got = scans.get(scan.id)
    assert got.results[0].status == scan_store.PATH_STATUS_HANDED_OFF
    assert got.results[0].worker_id == "w2"
    assert got.results[1].status == scan_store.PATH_STATUS_OK

    raw_after = json.loads(_fetchone(db, "SELECT results_json FROM scans WHERE id = ?", (scan.id,))[0])
    assert list(raw_after[0].keys()) == list(raw_before[0].keys())
    assert raw_after[0]["worker_id"] == "w2"
    assert raw_after[1] == raw_before[1]


def test_apply_handoff_skips_non_ok_scan_entries(db, pq, prov, scans):
    path = "TV/Show/ep.mkv"
    job = _submit(pq, path)
    scan = scans.create([path], False)
    scan.results[0].status = scan_store.PATH_STATUS_ERROR
    scans.save(scan)
    prov.record(canonical_path=path, scan_id=scan.id)

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True

    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_ERROR


def test_apply_handoff_without_ledger_row_still_moves_the_job(db, pq):
    path = "TV/Show/ep.mkv"
    job = _submit(pq, path)

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True

    after = pq.get(job.id)
    assert after.status == pending_queue.STATUS_PENDING
    assert after.worker_id is None


def test_apply_handoff_ledger_scan_missing_or_null(db, pq, prov, scans):
    path_null = "TV/Show/null.mkv"
    job_null = _submit(pq, path_null)
    ledger_null = prov.record(canonical_path=path_null, scan_id=None)

    path_gone = "TV/Show/gone.mkv"
    job_gone = _submit(pq, path_gone)
    gone_scan = scans.create([path_gone], False)
    gone_scan.results[0].status = scan_store.PATH_STATUS_OK
    scans.save(gone_scan)
    ledger_gone = prov.record(canonical_path=path_gone, scan_id=gone_scan.id)
    assert scans.delete(gone_scan.id) is True

    assert subgen_handoff.apply_handoff(db, job_null.id, "w2") is True
    assert subgen_handoff.apply_handoff(db, job_gone.id, "w2") is True

    for ledger_id in (ledger_null, ledger_gone):
        completed, outcome = _fetchone(
            db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger_id,)
        )
        assert completed is not None
        assert outcome == "handed_off"


def test_apply_handoff_is_one_transaction(db, pq, prov, scans):
    path_a = "TV/Show/a.mkv"
    job_a = _submit(pq, path_a, worker="w2", generation=7)
    ledger_a = prov.record(canonical_path=path_a, scan_id="scan-a")
    scan_a = scans.create([path_a], False)
    scan_a.results[0].status = scan_store.PATH_STATUS_OK
    scans.save(scan_a)
    # point the ledger at the real scan
    _exec(db, "UPDATE subs_generated SET scan_id = ? WHERE id = ?", (scan_a.id, ledger_a))

    path_b = "TV/Show/b.mkv"
    job_b = _submit(pq, path_b, worker="w2", generation=7)
    scan_b = scans.create([path_b], False)
    scan_b.results[0].status = scan_store.PATH_STATUS_OK
    scans.save(scan_b)
    ledger_b = prov.record(canonical_path=path_b, scan_id=scan_b.id)

    _exec(
        db,
        "CREATE TRIGGER fail_subs_upd BEFORE UPDATE ON subs_generated BEGIN SELECT RAISE(ABORT, 'boom'); END",
    )
    with pytest.raises(sqlite3.Error):
        subgen_handoff.apply_handoff(db, job_a.id, "w2")

    row_a = pq.get(job_a.id)
    assert row_a.status == pending_queue.STATUS_SUBMITTED
    assert row_a.worker_id == "w2"
    assert row_a.handoff_count == 0
    assert scans.get(scan_a.id).results[0].status == scan_store.PATH_STATUS_OK
    completed, outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger_a,)
    )
    assert completed is None
    assert outcome is None

    _exec(db, "DROP TRIGGER fail_subs_upd")
    _exec(
        db,
        "CREATE TRIGGER fail_scan_upd BEFORE UPDATE ON scans BEGIN SELECT RAISE(ABORT, 'boom'); END",
    )
    with pytest.raises(sqlite3.Error):
        subgen_handoff.apply_handoff(db, job_b.id, "w2")

    row_b = pq.get(job_b.id)
    assert row_b.status == pending_queue.STATUS_SUBMITTED
    assert row_b.worker_id == "w2"
    assert row_b.handoff_count == 0
    completed_b, outcome_b = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger_b,)
    )
    assert completed_b is None
    assert outcome_b is None
    assert scans.get(scan_b.id).results[0].status == scan_store.PATH_STATUS_OK


def test_apply_handoff_wrong_owner_is_noop(db, pq, prov):
    path = "TV/Show/ep.mkv"
    job = _submit(pq, path, worker="w3")
    before = pq.get(job.id)
    ledger = prov.record(canonical_path=path, scan_id=None)

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is False

    assert pq.get(job.id) == before
    completed, outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger,)
    )
    assert completed is None
    assert outcome is None


def test_apply_handoff_primary_owner_is_null(db, pq):
    path_a = "TV/Show/a.mkv"
    job_a = _submit(pq, path_a, worker=None)
    assert subgen_handoff.apply_handoff(db, job_a.id, "primary") is True
    row_a = pq.get(job_a.id)
    assert row_a.status == pending_queue.STATUS_PENDING
    assert row_a.worker_id is None
    assert row_a.handoff_count == 1
    assert row_a.handed_off_from == "primary"

    path_b = "TV/Show/b.mkv"
    job_b = _submit(pq, path_b, worker=None)
    before_b = pq.get(job_b.id)
    assert subgen_handoff.apply_handoff(db, job_b.id, "w2") is False
    assert pq.get(job_b.id) == before_b


def test_apply_handoff_not_submitted_is_noop(db, pq):
    pending_job = pq.enqueue("TV/Show/a.mkv")
    before = pq.get(pending_job.id)
    assert subgen_handoff.apply_handoff(db, pending_job.id, "w2") is False
    assert pq.get(pending_job.id) == before

    assert subgen_handoff.apply_handoff(db, "unknown-job-id", "w2") is False


def test_user_handoff_does_not_count(db, pq):
    job = _submit(pq, "TV/Show/ep.mkv", worker="w2", generation=7)

    assert subgen_handoff.apply_handoff(db, job.id, "w2", count=False) is True

    after = pq.get(job.id)
    assert after.status == pending_queue.STATUS_PENDING
    assert after.worker_id is None
    assert after.handoff_count == 0
    assert after.handed_off_from == "w2"
    assert after.submitted_generation is None


def test_hold_keeps_worker_and_count(db, pq, prov, scans):
    path = "TV/Show/ep.mkv"
    job = _submit(pq, path, worker="w2", generation=9)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = scans.create([path], False)
    scan.results[0].status = scan_store.PATH_STATUS_OK
    scans.save(scan)
    ledger = prov.record(canonical_path=path, scan_id=scan.id)

    assert subgen_handoff.apply_handoff(db, job.id, "w2", hold=True) is True

    after = pq.get(job.id)
    assert after.status == pending_queue.STATUS_PENDING
    assert after.worker_id == "w2"
    assert after.handoff_count == 1
    assert after.handed_off_from is None
    assert after.submitted_generation is None
    completed, outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger,)
    )
    assert completed is not None
    assert outcome == "handed_off"
    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_HANDED_OFF


def test_hold_for_primary_stores_literal_primary(db, pq):
    job = _submit(pq, "TV/Show/ep.mkv", worker=None, generation=3)

    assert subgen_handoff.apply_handoff(db, job.id, "primary", hold=True) is True

    stored = _fetchone(db, "SELECT worker_id FROM pending_queue WHERE id = ?", (job.id,))[0]
    assert stored == "primary"
    assert [j.id for j in pq.held_for("primary")] == [job.id]


def test_release_hold_clears_worker_not_count(db, pq):
    held_job = _submit(pq, "TV/Show/held.mkv")
    assert subgen_handoff.apply_handoff(db, held_job.id, "w2", hold=True) is True
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (held_job.id,))

    assert pq.release_hold(held_job.id) is True
    after = pq.get(held_job.id)
    assert after.status == pending_queue.STATUS_PENDING
    assert after.worker_id is None
    assert after.handoff_count == 1
    assert pq.release_hold(held_job.id) is False

    submitted = _submit(pq, "TV/Show/sub.mkv")
    assert pq.release_hold(submitted.id) is False
    assert pq.get(submitted.id).worker_id == "w2"

    unassigned = pq.enqueue("TV/Show/free.mkv")
    assert pq.release_hold(unassigned.id) is False
    assert pq.get(unassigned.id).worker_id is None


def test_submitted_for_and_held_for_filters(db, pq):
    jobs = [pq.enqueue(f"TV/Show/p{i}.mkv", source="gaps") for i in range(5)]
    pq.mark_submitted(jobs[0].id, worker_id=None)
    pq.mark_submitted(jobs[1].id, worker_id="primary")
    pq.mark_submitted(jobs[2].id, worker_id="w2")
    _exec(db, "UPDATE pending_queue SET worker_id = 'w2' WHERE id = ?", (jobs[3].id,))

    assert [j.id for j in pq.submitted_for_worker("primary")] == [jobs[0].id, jobs[1].id]
    assert [j.id for j in pq.submitted_for_worker("w2")] == [jobs[2].id]
    assert [j.id for j in pq.held_for("w2")] == [jobs[3].id]
    assert pq.held_for("primary") == []
    assert pq.submitted_for_worker("w3") == []


# ── is_arbitrated / is_folder_job ───────────────────────────────────


def test_is_arbitrated(db):
    gs = subgen_generations.GenerationStore(db)
    try:
        assert gs.bump("w2") == 1
        assert subgen_handoff.is_arbitrated(_FakePool(False), "primary", 1, gs) is False
        assert subgen_handoff.is_arbitrated(_FakePool(False), "w2", 0, gs) is False
        assert subgen_handoff.is_arbitrated(_FakePool(True), "w2", 1, gs) is False
        assert subgen_handoff.is_arbitrated(_FakePool(True), "w2", 0, gs) is True
        assert subgen_handoff.is_arbitrated(_FakePool(True), "primary", 1, gs) is True
        assert subgen_handoff.is_arbitrated(_FakePool(True), "w2", None, gs) is False
    finally:
        gs.close()


def test_is_folder_job(subarr_env):
    assert subgen_handoff.is_folder_job("TV/Show") is True
    assert subgen_handoff.is_folder_job("TV/Show/ep.mkv") is False
    assert subgen_handoff.is_folder_job("TV/Show/missing.mkv") is False
    assert subgen_handoff.is_folder_job("../x") is False


# ── HandoffCoordinator ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_folder_job_is_never_handed_off(subarr_env, db, pq, prov):
    job = pq.enqueue("TV/Show")
    pq.mark_submitted(job.id, worker_id="w2", generation=1)
    before = pq.get(job.id)
    ledger = prov.record(canonical_path="TV/Show", scan_id=None)

    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    result = await coord.resolve_loss(before)

    assert result == "lost"
    assert pq.get(job.id) == before
    completed, outcome = _fetchone(
        db, "SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger,)
    )
    assert completed is None
    assert outcome is None


@pytest.mark.asyncio
async def test_resolve_loss_uses_registry_state_and_policy(db, pq):
    # active + keep -> hold
    job = _submit(pq, "TV/Show/keep.mkv", worker="w2", generation=5)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="keep")])
    assert await coord.resolve_loss(job) == "hold"
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id == "w2"
    assert row.handoff_count == 0
    assert row.handed_off_from is None
    assert [j.id for j in pq.held_for("w2")] == [job.id]

    # active + hand_off -> hand_off
    job = _submit(pq, "TV/Show/hand.mkv", worker="w2", generation=5)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    assert await coord.resolve_loss(job) == "hand_off"
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id is None
    assert row.handoff_count == 1
    assert row.handed_off_from == "w2"

    # paused -> hold (any policy)
    job = _submit(pq, "TV/Show/paused.mkv", worker="w2", generation=5)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="paused", offline_policy="hand_off")])
    assert await coord.resolve_loss(job) == "hold"
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id == "w2"
    assert row.handoff_count == 0

    # removed from the registry -> disabled/hand_off
    job = _submit(pq, "TV/Show/gone.mkv", worker="w2", generation=5)
    coord = _coordinator(db, pq, workers=[])
    assert await coord.resolve_loss(job) == "hand_off"
    row = pq.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id is None
    assert row.handoff_count == 1
    assert row.handed_off_from == "w2"


@pytest.mark.asyncio
async def test_resolve_loss_returns_lost_when_row_already_moved(db, pq):
    job = _submit(pq, "TV/Show/ep.mkv", worker="w2", generation=5)
    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True
    after_first = pq.get(job.id)

    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    assert await coord.resolve_loss(job) == "lost"

    assert pq.get(job.id) == after_first
    assert pq.get(job.id).handoff_count == 1


@pytest.mark.asyncio
async def test_resolve_loss_returns_lost_on_apply_error(db, pq, monkeypatch, caplog):
    job = _submit(pq, "TV/Show/ep.mkv", worker="w2", generation=5)
    before = pq.get(job.id)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(subgen_handoff, "apply_handoff", boom)
    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])

    with caplog.at_level(logging.WARNING):
        assert await coord.resolve_loss(job) == "lost"

    assert pq.get(job.id) == before
    assert job.id in caplog.text
    assert any(r.levelno == logging.WARNING and job.id in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_worker_gone_moves_every_submitted_job_once(subarr_env, db, pq):
    plain = _submit(pq, "TV/Show/ep.mkv", worker="w2", generation=5)
    counted = _submit(pq, "TV/Show/ep2.mkv", worker="w2", generation=5)
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (counted.id,))
    folder = pq.enqueue("TV/Show")
    pq.mark_submitted(folder.id, worker_id="w2", generation=5)
    primary = _submit(pq, "TV/Show/ep3.mkv", worker=None, generation=5)

    coord = _coordinator(db, pq, workers=[_worker("w2", state="active", offline_policy="hand_off")])
    assert await coord.worker_gone("w2") == 1

    moved = pq.get(plain.id)
    assert moved.status == pending_queue.STATUS_PENDING
    assert moved.worker_id is None
    assert moved.handoff_count == 1
    assert moved.handed_off_from == "w2"
    assert moved.submitted_generation is None

    still = pq.get(counted.id)
    assert still.status == pending_queue.STATUS_SUBMITTED
    assert still.worker_id == "w2"
    assert still.handoff_count == 1

    assert pq.get(folder.id).status == pending_queue.STATUS_SUBMITTED
    assert pq.get(folder.id).worker_id == "w2"

    untouched = pq.get(primary.id)
    assert untouched.status == pending_queue.STATUS_SUBMITTED
    assert untouched.worker_id is None
    assert untouched.handoff_count == 0
    assert untouched.submitted_generation == 5
    assert untouched.handed_off_from is None

    assert await coord.worker_gone("w2") == 0
    assert pq.get(counted.id).status == pending_queue.STATUS_SUBMITTED
    assert pq.get(folder.id).status == pending_queue.STATUS_SUBMITTED


# ── review additions (#674): branches the first test set left open ──


def test_apply_handoff_marks_a_later_scan_of_the_same_path(db, pq, prov, scans):
    # #287: a re-search of an in-flight path reuses the open ledger row, which
    # keeps the FIRST scan id; the later scan's own "ok" entry must be handed
    # off too, even when the first scan is gone. Scans before the ledger row,
    # and other paths whose name contains this one, stay untouched.
    path = "TV/Show/two-rows.mkv"
    older = scans.create([path], False)
    older.results[0].status = scan_store.PATH_STATUS_OK
    scans.save(older)
    _exec(db, "UPDATE scans SET created_at = 1.0 WHERE id = ?", (older.id,))
    _exec(
        db,
        "INSERT INTO subs_generated (canonical_path, scan_id, source, queued_at, completed_at) "
        "VALUES (?, ?, 'subgenscan', 0.5, 0.9)",
        (path, older.id),
    )
    job = _submit(pq, path)
    first = scans.create([path], False)
    prov.record(canonical_path=path, scan_id=first.id)
    assert scans.delete(first.id) is True
    later = scans.create([path, path + ".bak"], False)
    for r in later.results:
        r.status = scan_store.PATH_STATUS_OK
    scans.save(later)
    assert prov.record(canonical_path=path, scan_id=later.id) is not None  # reuses the open row

    assert subgen_handoff.apply_handoff(db, job.id, "w2") is True
    statuses = [r.status for r in scans.get(later.id).results]
    assert statuses == [scan_store.PATH_STATUS_HANDED_OFF, scan_store.PATH_STATUS_OK]
    assert scans.get(older.id).results[0].status == scan_store.PATH_STATUS_OK


@pytest.mark.asyncio
async def test_resolve_loss_returns_lost_for_second_loss(db, pq):
    job = _submit(pq, "TV/Show/lost.mkv")
    _exec(db, "UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    coord = _coordinator(db, pq, workers=[_worker("w2")])
    assert await coord.resolve_loss(pq.get(job.id)) == "lost"
    assert pq.get(job.id).status == pending_queue.STATUS_SUBMITTED


@pytest.mark.asyncio
async def test_worker_gone_folder_first_does_not_stop_later_jobs(subarr_env, db, pq):
    folder = pq.enqueue("TV/Show")
    pq.mark_submitted(folder.id, worker_id="w2", generation=5)
    plain = _submit(pq, "TV/Show/after-folder.mkv", worker="w2", generation=5)
    assert [j.id for j in pq.submitted_for_worker("w2")][0] == folder.id

    coord = _coordinator(db, pq, workers=[_worker("w2")])
    assert await coord.worker_gone("w2") == 1
    assert pq.get(plain.id).status == pending_queue.STATUS_PENDING
    assert pq.get(folder.id).status == pending_queue.STATUS_SUBMITTED
