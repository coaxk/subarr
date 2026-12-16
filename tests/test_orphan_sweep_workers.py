"""#674: per-worker orphan sweep, hand-off instead of loss, and restart reconcile.

Edge cases covered (each test pins one rule of the task brief):
Store sweep / remove:
1.  sweep with worker=w2 touches only w2's rows; NULL/primary rows are untouched
    (and worker=primary matches NULL).
2.  the sweep maps paths with that worker's own prefix override.
3.  worker=None, skip=None keeps today's behaviour: primary and w2 rows are both
    removed when absent, a row inside grace is kept.
4.  grace boundary: age exactly 60.0 s is acted on, 59.9 s is kept.
5.  skip is consulted only for removal candidates (never a listed row or one
    inside grace); skip True keeps the candidate and it is not counted.
6.  pending / held rows are never touched.
7.  remove_submitted matches owner + submitted only; primary matches NULL and
    the literal "primary".
Feeder:
8.  an unreadable worker is never swept; a readable worker's absent old rows
    are removed in the same tick.
9.  an arbitrated row is handed off (pending, handed_off_from, count 1), not
    deleted.
10. a boot bump (bump_all) blocks the sweep and hands the row off.
11. an arbitrated row with handoff_count 1 is LOST -> deleted.
12. an unchanged generation sweeps as today; resolve_loss is never called.
13. a single-worker pool never arbitrates; the row is swept as today.
14. a folder job is swept as today; resolve_loss is never called.
15. keep policy holds the arbitrated row (pending, worker_id w2).
16. no coordinator wired: per-worker sweep still works and an unreadable
    worker's row stays.
17. resolve_loss raising leaves the row and the tick still submits.
18. LOST after the row was already moved does not delete the row.
Restart:
19. per-worker restart reconcile orphans/hands off only w2's results, keeps
    primary's ok results, and calls mark_orphaned_before with only_worker w2.
20. no grace wait: a just-submitted w2 job is handed off on a detected restart.
21. blip: the restarted worker still lists the job -> row and scan stay.
22. lost on a second restart: handoff_count 1 -> row deleted, result orphaned.
23. single-mode identity: queue() with no args, mark_orphaned_before without
    only_worker, pending/coordinator untouched.
24. multi with a failing queue read: every w2 job is handed off, call returns.
25. hand_off_gone_worker multi hands off, and keep policy holds.
26. hand_off_gone_worker single worker / coordinator None returns 0 without
    calling the coordinator.
App wiring:
27. app.state wires the coordinator into the feeder and the watchdog hooks,
    with no on_restart.
28. the restart hook stamps subgen_restart_detected_at only for primary.
"""

from __future__ import annotations

import time
import types
from types import SimpleNamespace

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr import (
    pending_queue,
    provenance,
    scan_store,
    subgen_handoff,
    subgen_workers,
    worker_restart,
)
from subarr.migrate import run_migrations

# ── helpers ─────────────────────────────────────────────────────────


class _SubmitRecorder:
    def __init__(self):
        self.jobs = []

    async def __call__(self, job):
        self.jobs.append(job)


def _worker(wid, level=1, **kw):
    return subgen_workers.Worker(wid, wid, f"http://{wid}:9000", level=level, **kw)


def _q(queued=(), processing=()):
    return {
        "queued": [{"path": p} for p in queued],
        "processing": [{"path": p} for p in processing],
        "queued_count": len(queued),
        "processing_count": len(processing),
    }


def _state(queued=(), processing=(), *, fail=False):
    return {"queue": _q(queued, processing), "fail": fail}


def _handler(state):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            if state.get("fail"):
                return httpx.Response(500, json={"detail": "queue read failed"})
            return httpx.Response(200, json=state["queue"])
        return base(req)

    return handler


class _Registry:
    def __init__(self, workers):
        self._by_id = {w.id: w for w in workers}

    def get(self, worker_id: str):
        if worker_id not in self._by_id:
            raise KeyError(worker_id)
        return self._by_id[worker_id]


def _db_store_gens(tmp_path, name="sweep.db"):
    db = tmp_path / name
    run_migrations(db)
    return db, pending_queue.PendingQueueStore(db), _gens_store(db)


def _gens_store(db):
    from subarr.subgen_generations import GenerationStore

    return GenerationStore(db)


def _store(tmp_path, name="sweep.db"):
    return _db_store_gens(tmp_path, name)[1]


def _submit(store, canonical, *, worker=None, generation=None, age=None):
    job = store.enqueue(canonical, source="gaps")
    store.mark_submitted(job.id, worker_id=worker, generation=generation)
    if age is not None:
        store._conn.execute(
            "UPDATE pending_queue SET submitted_at = ? WHERE id = ?",
            (time.time() - age, job.id),
        )
    return job


def _pool(primary_state=None, w2_state=None, primary_kw=None, w2_kw=None):
    primary = _worker("primary", level=1, **(primary_kw or {}))
    w2 = _worker("w2", level=2, **(w2_kw or {}))
    p_state = primary_state if primary_state is not None else _state()
    b_state = w2_state if w2_state is not None else _state()
    pool, _requests = make_pool(
        {
            "primary": (primary, _handler(p_state)),
            "w2": (w2, _handler(b_state)),
        }
    )
    return pool


def _coordinator(db, store, pool, generations=None):
    return subgen_handoff.HandoffCoordinator(
        db_path=db,
        pending=store,
        pool=pool,
        registry=_Registry(pool.workers),
        generations=generations,
    )


def _feeder(store, subgen, submit, *, generations=None, coordinator=None, target=0):
    from subarr.pending_feeder import PendingQueueFeeder

    return PendingQueueFeeder(
        store=store,
        subgen_provider=lambda: subgen,
        submit_job=submit,
        target_depth_provider=lambda: target,
        paused_provider=lambda: False,
        caps_provider=lambda: None,
        arena_inflight_provider=lambda: 0,
        generations=generations,
        handoff_coordinator=coordinator,
    )


class _SpyCoordinator:
    def __init__(self, *, decision=subgen_handoff.LOST):
        self.jobs = []
        self._decision = decision

    async def resolve_loss(self, job):
        self.jobs.append(job.id)
        return self._decision


def _restart_env(tmp_path, name="restart.db"):
    db = tmp_path / name
    run_migrations(db)
    return (
        db,
        pending_queue.PendingQueueStore(db),
        scan_store.ScanStore(db),
        provenance.ProvenanceStore(db),
    )


def _make_scan(scans, created_at, entries):
    """entries: [(path, status, worker_id)]. created_at written in SQL."""
    scan = scans.create([p for p, _st, _wid in entries], False)
    for result, (_p, status, wid) in zip(scan.results, entries):
        result.status = status
        result.worker_id = wid
    scans.save(scan)
    scans._conn.execute("UPDATE scans SET created_at = ? WHERE id = ?", (created_at, scan.id))
    return scan


# ── store sweep / remove_submitted ──────────────────────────────────


def test_sweep_only_touches_rows_of_given_worker(subarr_env, tmp_path):
    store = _store(tmp_path)
    p = _submit(store, "TV/p.mkv", worker=None, age=120)
    w = _submit(store, "TV/w.mkv", worker="w2", age=120)

    n = store.resolve_orphaned_submitted(set(), older_than_s=60.0, worker=_worker("w2"))
    assert n == 1
    assert store.get(p.id) is not None
    assert store.get(w.id) is None

    # "primary" matches the NULL storage form (D1).
    n2 = store.resolve_orphaned_submitted(set(), older_than_s=60.0, worker=_worker("primary"))
    assert n2 == 1
    assert store.get(p.id) is None


def test_sweep_maps_paths_with_workers_prefix(subarr_env, tmp_path):
    store = _store(tmp_path)
    w2 = _worker("w2", path_overrides={"": "/d"})
    job = _submit(store, "TV/a.mkv", worker="w2", age=120)

    assert store.resolve_orphaned_submitted({"/d/TV/a.mkv"}, older_than_s=60.0, worker=w2) == 0
    assert store.get(job.id) is not None

    assert store.resolve_orphaned_submitted({"/media/TV/a.mkv"}, older_than_s=60.0, worker=w2) == 1
    assert store.get(job.id) is None


def test_sweep_worker_none_is_todays_behaviour(subarr_env, tmp_path):
    store = _store(tmp_path)
    p = _submit(store, "TV/p.mkv", worker=None, age=120)
    w = _submit(store, "TV/w.mkv", worker="w2", age=120)
    fresh = _submit(store, "TV/fresh.mkv", worker=None, age=10)

    assert store.resolve_orphaned_submitted(set(), older_than_s=60.0) == 2
    assert store.get(p.id) is None
    assert store.get(w.id) is None
    assert store.get(fresh.id) is not None


def test_sweep_grace_boundary(subarr_env, tmp_path, monkeypatch):
    import subarr.pending_queue as pq_mod

    store = _store(tmp_path)
    at_boundary = _submit(store, "TV/at.mkv", worker="w2")
    before = _submit(store, "TV/before.mkv", worker="w2")
    monkeypatch.setattr(pq_mod, "time", types.SimpleNamespace(time=lambda: 1000.0))
    store._conn.execute("UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (940.0, at_boundary.id))
    store._conn.execute("UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (940.1, before.id))

    n = store.resolve_orphaned_submitted(set(), older_than_s=60.0, worker=_worker("w2"))
    assert n == 1
    assert store.get(at_boundary.id) is None
    assert store.get(before.id) is not None


def test_sweep_skip_only_for_removal_candidates(subarr_env, tmp_path, monkeypatch):
    import subarr.pending_queue as pq_mod

    store = _store(tmp_path)
    listed = _submit(store, "TV/listed.mkv", worker="w2")
    young = _submit(store, "TV/young.mkv", worker="w2")
    cand = _submit(store, "TV/cand.mkv", worker="w2")
    monkeypatch.setattr(pq_mod, "time", types.SimpleNamespace(time=lambda: 1000.0))
    store._conn.execute("UPDATE pending_queue SET submitted_at = 900.0 WHERE id = ?", (listed.id,))
    store._conn.execute("UPDATE pending_queue SET submitted_at = 970.0 WHERE id = ?", (young.id,))
    store._conn.execute("UPDATE pending_queue SET submitted_at = 900.0 WHERE id = ?", (cand.id,))

    seen = []

    def skip(job):
        seen.append(job.canonical_path)
        return True

    n = store.resolve_orphaned_submitted(
        {"/media/TV/listed.mkv"},
        older_than_s=60.0,
        worker=_worker("w2"),
        skip=skip,
    )
    assert n == 0
    assert seen == ["TV/cand.mkv"]
    assert store.get(cand.id) is not None
    assert store.get(young.id) is not None
    assert store.get(listed.id) is not None


def test_sweep_never_touches_pending_or_held_rows(subarr_env, tmp_path):
    store = _store(tmp_path)
    held = store.enqueue("TV/held.mkv", source="gaps")
    store._conn.execute(
        "UPDATE pending_queue SET worker_id = ?, created_at = ? WHERE id = ?",
        ("w2", time.time() - 10000, held.id),
    )
    plain = store.enqueue("TV/plain.mkv", source="gaps")
    store._conn.execute(
        "UPDATE pending_queue SET created_at = ? WHERE id = ?",
        (time.time() - 10000, plain.id),
    )

    assert store.resolve_orphaned_submitted(set(), older_than_s=60.0, worker=_worker("w2")) == 0
    assert store.get(held.id).status == pending_queue.STATUS_PENDING
    assert store.get(held.id).worker_id == "w2"
    assert store.get(plain.id).status == pending_queue.STATUS_PENDING

    # The legacy no-worker sweep also never touches pending rows.
    assert store.resolve_orphaned_submitted(set(), older_than_s=60.0) == 0


def test_remove_submitted_owner_status_and_primary_matching(subarr_env, tmp_path):
    store = _store(tmp_path)

    # Deletes a submitted row of that owner.
    w2 = _submit(store, "TV/w2.mkv", worker="w2")
    assert store.remove_submitted(w2.id, owner="w2") is True
    assert store.get(w2.id) is None

    # Keeps a pending (handed-off) row even if it names the worker.
    handed = store.enqueue("TV/handed.mkv", source="gaps")
    store._conn.execute(
        "UPDATE pending_queue SET status = ?, worker_id = ? WHERE id = ?",
        (pending_queue.STATUS_PENDING, "w2", handed.id),
    )
    assert store.remove_submitted(handed.id, owner="w2") is False
    assert store.get(handed.id) is not None

    # Refuses another worker's row.
    other = _submit(store, "TV/other.mkv", worker="w3")
    assert store.remove_submitted(other.id, owner="w2") is False
    assert store.get(other.id) is not None

    # Missing row.
    assert store.remove_submitted("no-such-job", owner="w2") is False

    # owner "primary" matches NULL and the literal "primary", never w2.
    p_null = _submit(store, "TV/pnull.mkv", worker=None)
    p_lit = _submit(store, "TV/plit.mkv", worker="primary")
    w2_other = _submit(store, "TV/w2other.mkv", worker="w2")
    assert store.remove_submitted(p_null.id, owner="primary") is True
    assert store.remove_submitted(p_lit.id, owner="primary") is True
    assert store.remove_submitted(w2_other.id, owner="primary") is False
    assert store.get(p_null.id) is None
    assert store.get(p_lit.id) is None
    assert store.get(w2_other.id) is not None


# ── feeder sweep ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unreadable_worker_never_swept(subarr_env, tmp_path):
    _db, store, _gens = _db_store_gens(tmp_path, "unreadable.db")
    pool = _pool(primary_state=_state(), w2_state=_state(fail=True))
    p = _submit(store, "TV/p.mkv", worker=None, age=120)
    w = _submit(store, "TV/w.mkv", worker="w2", age=120)

    feeder = _feeder(store, pool, _SubmitRecorder(), target=0)
    await feeder.tick()

    assert store.get(p.id) is None  # primary was readable, its old row removed
    assert store.get(w.id) is not None  # unreadable w2's row untouched
    assert store.get(w.id).status == pending_queue.STATUS_SUBMITTED
    await pool.aclose()


@pytest.mark.asyncio
async def test_arbitrated_row_is_handed_off_not_deleted(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "handoff.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=61)
    gens.bump("w2")
    pool = _pool()
    coord = _coordinator(db, store, pool, gens)
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord, target=0)

    assert await feeder.tick() == 0

    row = store.get(job.id)
    assert row is not None
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    assert row.handoff_count == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_boot_bump_blocks_sweep(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "boot.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=120)
    gens.bump_all(["primary", "w2"])
    pool = _pool()
    coord = _coordinator(db, store, pool, gens)
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord, target=0)

    await feeder.tick()

    row = store.get(job.id)
    assert row is not None
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    assert row.handoff_count == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_arbitrated_second_time_is_lost_and_deleted(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "lost2.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    store._conn.execute("UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    gens.bump("w2")
    pool = _pool()
    coord = _coordinator(db, store, pool, gens)
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord, target=0)

    await feeder.tick()

    assert store.get(job.id) is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_unchanged_generation_sweeps_as_today(subarr_env, tmp_path):
    _db, store, gens = _db_store_gens(tmp_path, "samegen.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=120)
    pool = _pool()
    spy = _SpyCoordinator()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=spy, target=0)

    await feeder.tick()

    assert store.get(job.id) is None
    assert spy.jobs == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_worker_never_arbitrates(subarr_env, tmp_path):
    _db, store, gens = _db_store_gens(tmp_path, "single.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=gens.get("w2"), age=120)
    gens.bump("w2")
    w = _worker("w2", level=1)
    pool, _requests = make_pool({"w2": (w, _handler(_state()))})
    spy = _SpyCoordinator()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=spy, target=0)

    await feeder.tick()

    assert store.get(job.id) is None
    assert spy.jobs == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_folder_job_is_swept_as_today(subarr_env, tmp_path, monkeypatch):
    _db, store, gens = _db_store_gens(tmp_path, "folder.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")
    monkeypatch.setattr(subgen_handoff, "is_folder_job", lambda _p: True)
    pool = _pool()
    spy = _SpyCoordinator()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=spy, target=0)

    await feeder.tick()

    assert store.get(job.id) is None
    assert spy.jobs == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_keep_policy_holds_arbitrated_row(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "keep.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")
    pool = _pool(w2_kw={"offline_policy": "keep"})
    coord = _coordinator(db, store, pool, gens)
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord, target=0)

    await feeder.tick()

    row = store.get(job.id)
    assert row is not None
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id == "w2"
    assert row.handoff_count == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_no_coordinator_wired_per_worker_sweep(subarr_env, tmp_path):
    _db, store, gens = _db_store_gens(tmp_path, "nocoord.db")
    pool = _pool(primary_state=_state(), w2_state=_state(fail=True))
    p = _submit(store, "TV/p.mkv", worker=None, age=120)
    w = _submit(store, "TV/w.mkv", worker="w2", age=120)
    gens.bump("w2")

    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=None, target=0)
    await feeder.tick()

    assert store.get(p.id) is None  # readable primary's absent old row removed
    assert store.get(w.id) is not None  # unreadable w2's row stays
    await pool.aclose()


@pytest.mark.asyncio
async def test_resolve_loss_raising_leaves_row_and_tick_submits(subarr_env, tmp_path):
    _db, store, gens = _db_store_gens(tmp_path, "raise.db")
    bad = _submit(store, "TV/bad.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")
    good = store.enqueue("TV/good.mkv", source="gaps")

    class _RaisingCoord:
        async def resolve_loss(self, job):
            raise RuntimeError("coordinator down")

    pool = _pool()
    rec = _SubmitRecorder()
    feeder = _feeder(store, pool, rec, generations=gens, coordinator=_RaisingCoord(), target=2)

    assert await feeder.tick() == 1

    assert [j.canonical_path for j in rec.jobs] == ["TV/good.mkv"]
    row = store.get(bad.id)
    assert row is not None
    assert row.status == pending_queue.STATUS_SUBMITTED
    assert store.get(good.id).status == pending_queue.STATUS_SUBMITTED
    await pool.aclose()


@pytest.mark.asyncio
async def test_lost_after_row_already_moved_is_not_deleted(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "moved.db")
    job = _submit(store, "TV/a.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")

    class _MovesThenLost:
        async def resolve_loss(self, job):
            subgen_handoff.apply_handoff(db, job.id, "w2", count=True)
            return subgen_handoff.LOST

    pool = _pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=_MovesThenLost(), target=0)

    await feeder.tick()

    row = store.get(job.id)
    assert row is not None
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    await pool.aclose()


# ── restart reconcile ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restart_reconcile_is_per_worker(subarr_env, tmp_path, monkeypatch):
    db, pending, scans, prov = _restart_env(tmp_path, "r19.db")
    pool = _pool()
    coord = _coordinator(db, pending, pool)
    detected = 1_000_000.0
    scan = _make_scan(
        scans,
        detected - 100,
        [
            ("TV/w2handed.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/w2orphan.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/primary.mkv", scan_store.PATH_STATUS_OK, None),
        ],
    )
    job = pending.enqueue("TV/w2handed.mkv", source="gaps")
    pending.mark_submitted(job.id, worker_id="w2", generation=0)
    prov.record(canonical_path="TV/w2handed.mkv", scan_id=scan.id)

    calls = []
    orig = scans.mark_orphaned_before

    def spy(cutoff_epoch, completed_paths=None, live_basenames=None, only_worker=None):
        calls.append(
            {
                "cutoff": cutoff_epoch,
                "completed_paths": completed_paths,
                "live_basenames": live_basenames,
                "only_worker": only_worker,
            }
        )
        return orig(
            cutoff_epoch,
            completed_paths=completed_paths,
            live_basenames=live_basenames,
            only_worker=only_worker,
        )

    monkeypatch.setattr(scans, "mark_orphaned_before", spy)

    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=detected,
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=coord,
    )

    assert n == 1
    got = {r.path: r.status for r in scans.get(scan.id).results}
    assert got == {
        "TV/w2handed.mkv": scan_store.PATH_STATUS_HANDED_OFF,
        "TV/w2orphan.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/primary.mkv": scan_store.PATH_STATUS_OK,
    }
    assert len(calls) == 1
    assert calls[0]["cutoff"] == detected
    assert calls[0]["only_worker"] == "w2"
    assert calls[0]["live_basenames"] == set()
    row = pending.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    await pool.aclose()


@pytest.mark.asyncio
async def test_restart_handoff_does_not_wait_for_grace(subarr_env, tmp_path):
    db, pending, scans, prov = _restart_env(tmp_path, "r20.db")
    pool = _pool()
    coord = _coordinator(db, pending, pool)
    job = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(job.id, worker_id="w2", generation=0)
    assert time.time() - pending.get(job.id).submitted_at < 5.0

    await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=time.time(),
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=coord,
    )

    row = pending.get(job.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.handed_off_from == "w2"
    assert row.handoff_count == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_restart_blip_keeps_listed_job(subarr_env, tmp_path):
    db, pending, scans, prov = _restart_env(tmp_path, "r21.db")
    pool = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    coord = _coordinator(db, pending, pool)
    detected = time.time()
    job = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(job.id, worker_id="w2", generation=0)
    scan = _make_scan(scans, detected - 100, [("TV/a.mkv", scan_store.PATH_STATUS_OK, "w2")])

    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=detected,
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=coord,
    )

    assert pending.get(job.id).status == pending_queue.STATUS_SUBMITTED
    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_OK
    assert n == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_restart_lost_on_second_restart_deletes_and_orphans(subarr_env, tmp_path):
    db, pending, scans, prov = _restart_env(tmp_path, "r22.db")
    pool = _pool()
    coord = _coordinator(db, pending, pool)
    detected = time.time()
    job = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(job.id, worker_id="w2", generation=0)
    pending._conn.execute("UPDATE pending_queue SET handoff_count = 1 WHERE id = ?", (job.id,))
    scan = _make_scan(scans, detected - 100, [("TV/a.mkv", scan_store.PATH_STATUS_OK, "w2")])

    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=detected,
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=coord,
    )

    assert pending.get(job.id) is None
    assert scans.get(scan.id).results[0].status == scan_store.PATH_STATUS_ORPHANED
    assert n == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_mode_identity(subarr_env):
    class _Exploding:
        def __getattr__(self, name):
            raise AssertionError(f"single mode must not touch {name}")

    class _FakeSubgen:
        def __init__(self):
            self.queue_calls = []

        async def queue(self, *args, **kwargs):
            self.queue_calls.append((args, kwargs))
            return {"queued": [{"path": "/media/TV/live.mkv"}], "processing": []}

    class _FakeProvenance:
        def __init__(self):
            self.since = []

        def completed_paths_since(self, since):
            self.since.append(since)
            return {"TV/done.mkv"}

    class _RecordingScans:
        def __init__(self):
            self.calls = []

        def mark_orphaned_before(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return 3

    fake = _FakeSubgen()
    prov = _FakeProvenance()
    rec = _RecordingScans()

    n = await worker_restart.reconcile_worker_restart(
        worker_id="primary",
        detected_at=12345.0,
        subgen=fake,
        scans=rec,
        provenance=prov,
        pending=_Exploding(),
        coordinator=_Exploding(),
    )

    assert n == 3
    assert fake.queue_calls == [((), {})]
    assert prov.since == [12345.0 - 86400]
    assert len(rec.calls) == 1
    args, kwargs = rec.calls[0]
    assert args == (12345.0,)
    assert kwargs == {
        "completed_paths": {"TV/done.mkv"},
        "live_basenames": {"live.mkv"},
    }


@pytest.mark.asyncio
async def test_multi_queue_read_failure_defers_submitted_jobs(subarr_env, tmp_path):
    db, pending, scans, prov = _restart_env(tmp_path, "r24.db")
    pool = _pool(w2_state=_state(fail=True))
    coord = _coordinator(db, pending, pool)
    a = pending.enqueue("TV/a.mkv", source="gaps")
    b = pending.enqueue("TV/b.mkv", source="gaps")
    for job in (a, b):
        pending.mark_submitted(job.id, worker_id="w2", generation=0)

    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=time.time(),
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=coord,
    )

    assert isinstance(n, int)
    for job in (a, b):
        row = pending.get(job.id)
        assert row is not None
        assert row.status == pending_queue.STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert row.handoff_count == 0
        assert row.handed_off_from is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_hand_off_gone_worker_multi_hands_off_or_holds(subarr_env, tmp_path):
    # (a) active hand_off policy -> every w2 job handed off.
    db, pending, _scans, _prov = _restart_env(tmp_path, "r25a.db")
    pool = _pool()
    coord = _coordinator(db, pending, pool)
    a = pending.enqueue("TV/a.mkv", source="gaps")
    b = pending.enqueue("TV/b.mkv", source="gaps")
    for job in (a, b):
        pending.mark_submitted(job.id, worker_id="w2", generation=0)

    moved = await worker_restart.hand_off_gone_worker(worker_id="w2", subgen=pool, coordinator=coord)
    assert moved == 2
    for job in (a, b):
        row = pending.get(job.id)
        assert row.status == pending_queue.STATUS_PENDING
        assert row.handed_off_from == "w2"
    await pool.aclose()

    # (b) keep policy -> held for w2.
    db2, pending2, _scans2, _prov2 = _restart_env(tmp_path, "r25b.db")
    pool2 = _pool(w2_kw={"offline_policy": "keep"})
    coord2 = _coordinator(db2, pending2, pool2)
    c = pending2.enqueue("TV/c.mkv", source="gaps")
    pending2.mark_submitted(c.id, worker_id="w2", generation=0)

    moved2 = await worker_restart.hand_off_gone_worker(worker_id="w2", subgen=pool2, coordinator=coord2)
    assert moved2 == 1
    row = pending2.get(c.id)
    assert row.status == pending_queue.STATUS_PENDING
    assert row.worker_id == "w2"
    await pool2.aclose()


@pytest.mark.asyncio
async def test_hand_off_gone_worker_single_and_no_coordinator(subarr_env, tmp_path):
    class _SpyCoord:
        def __init__(self):
            self.calls = 0

        async def worker_gone(self, worker_id):
            self.calls += 1
            raise AssertionError("must not be called")

    spy = _SpyCoord()
    w = _worker("w2", level=1)
    single_pool, _requests = make_pool({"w2": (w, _handler(_state()))})
    assert await worker_restart.hand_off_gone_worker(worker_id="w2", subgen=single_pool, coordinator=spy) == 0
    assert spy.calls == 0
    await single_pool.aclose()

    pool = _pool()
    assert await worker_restart.hand_off_gone_worker(worker_id="w2", subgen=pool, coordinator=None) == 0
    await pool.aclose()


# ── app wiring ──────────────────────────────────────────────────────


def test_app_wires_coordinator_and_watchdog_hooks(app_with_stub):
    st = app_with_stub.app.state
    assert st.subgen_watchdog._on_worker_restart is not None
    assert st.subgen_watchdog._on_worker_gone is not None
    assert st.subgen_watchdog._on_restart is None
    assert st.queue_feeder._handoff_coordinator is st.handoff_coordinator
    assert callable(getattr(st.handoff_coordinator, "resolve_loss", None))


def test_app_restart_hook_stamps_only_primary(app_with_stub, monkeypatch):
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(worker_restart, "reconcile_worker_restart", record)
    st = app_with_stub.app.state
    old = SimpleNamespace(subarr_subgen_patch_rev="a", version="1")
    new = SimpleNamespace(subarr_subgen_patch_rev="b", version="2")
    assert st.subgen_restart_detected_at is None

    app_with_stub.portal.call(st.subgen_watchdog._on_worker_restart, "w2", old, new, 111.0)
    assert st.subgen_restart_detected_at is None

    app_with_stub.portal.call(st.subgen_watchdog._on_worker_restart, "primary", old, new, 222.0)
    assert st.subgen_restart_detected_at == 222.0

    assert [c["worker_id"] for c in calls] == ["w2", "primary"]


# ── review pins (diffmut survivors of the builder run) ──────────────


def test_legacy_sweep_grace_boundary_and_young_row_first(subarr_env, tmp_path, monkeypatch):
    """worker=None, skip=None path: exactly at the cutoff is removed, and a
    young row listed FIRST does not stop the walk over the older rows."""
    import subarr.pending_queue as pq_mod

    store = _store(tmp_path)
    young = _submit(store, "TV/young.mkv")
    at = _submit(store, "TV/at.mkv")
    inside = _submit(store, "TV/inside.mkv")
    monkeypatch.setattr(pq_mod, "time", types.SimpleNamespace(time=lambda: 1000.0))
    for job, ts in ((young, 990.0), (at, 940.0), (inside, 940.1)):
        store._conn.execute("UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (ts, job.id))

    assert store.resolve_orphaned_submitted(set(), older_than_s=60.0) == 1
    assert store.get(young.id) is not None
    assert store.get(at.id) is None
    assert store.get(inside.id) is not None


def test_sweep_skipped_candidate_does_not_stop_the_walk(subarr_env, tmp_path):
    store = _store(tmp_path)
    kept = _submit(store, "TV/kept.mkv", worker="w2", age=120)
    gone = _submit(store, "TV/gone.mkv", worker="w2", age=120)

    n = store.resolve_orphaned_submitted(
        set(),
        older_than_s=60.0,
        worker=_worker("w2"),
        skip=lambda job: job.id == kept.id,
    )
    assert n == 1
    assert store.get(kept.id) is not None
    assert store.get(gone.id) is None


@pytest.mark.asyncio
async def test_resolve_loss_raising_for_one_job_still_resolves_the_next(subarr_env, tmp_path):
    db, store, gens = _db_store_gens(tmp_path, "raise-one.db")
    first = _submit(store, "TV/first.mkv", worker="w2", generation=0, age=120)
    second = _submit(store, "TV/second.mkv", worker="w2", generation=0, age=120)
    gens.bump("w2")

    class _RaiseFirst:
        def __init__(self):
            self.seen = []

        async def resolve_loss(self, job):
            self.seen.append(job.id)
            if job.id == first.id:
                raise RuntimeError("boom")
            return subgen_handoff.LOST

    coord = _RaiseFirst()
    pool = _pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=gens, coordinator=coord)
    await feeder.tick()

    assert set(coord.seen) == {first.id, second.id}
    assert store.get(first.id) is not None
    assert store.get(second.id) is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_one_worker_sweep_failing_does_not_stop_the_next_worker(subarr_env, tmp_path, monkeypatch):
    _db, store, _gens = _db_store_gens(tmp_path, "worker-fail.db")
    p = _submit(store, "TV/p.mkv", worker=None, age=120)
    w = _submit(store, "TV/w.mkv", worker="w2", age=120)
    orig = store.resolve_orphaned_submitted
    order = []

    def flaky(live, *, older_than_s, worker=None, skip=None):
        order.append(worker.id)
        if worker.id == "primary":
            raise RuntimeError("primary sweep exploded")
        return orig(live, older_than_s=older_than_s, worker=worker, skip=skip)

    monkeypatch.setattr(store, "resolve_orphaned_submitted", flaky)
    pool = _pool()
    feeder = _feeder(store, pool, _SubmitRecorder())
    await feeder.tick()

    assert order == ["primary", "w2"]
    assert store.get(p.id) is not None
    assert store.get(w.id) is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_coordinator_without_generations_is_a_plain_sweep(subarr_env, tmp_path):
    _db, store, _gens = _db_store_gens(tmp_path, "nogens.db")
    w = _submit(store, "TV/w.mkv", worker="w2", generation=0, age=120)
    spy = _SpyCoordinator()
    pool = _pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), generations=None, coordinator=spy)
    await feeder.tick()

    assert store.get(w.id) is None
    assert spy.jobs == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_mode_reads_processing_and_ignores_junk_items(subarr_env):
    class _FakeSubgen:
        async def queue(self):
            return {
                "processing": [{"path": "/media/TV/p.mkv"}],
                "queued": ["junk", {"nopath": 1}, {"path": "/media/TV/q.mkv"}],
            }

    class _Scans:
        def __init__(self):
            self.kwargs = None

        def mark_orphaned_before(self, *args, **kwargs):
            self.kwargs = kwargs
            return 0

    scans = _Scans()
    await worker_restart.reconcile_worker_restart(
        worker_id="primary",
        detected_at=5000.0,
        subgen=_FakeSubgen(),
        scans=scans,
        provenance=SimpleNamespace(completed_paths_since=lambda since: set()),
        pending=None,
        coordinator=None,
    )
    assert scans.kwargs["live_basenames"] == {"p.mkv", "q.mkv"}


@pytest.mark.asyncio
async def test_multi_restart_uses_a_24h_provenance_window(subarr_env, tmp_path):
    _db, pending, _scans, _prov = _restart_env(tmp_path, "window.db")
    pool = _pool()
    since = []

    class _Scans:
        def mark_orphaned_before(self, *args, **kwargs):
            return 0

    def completed_paths_since(ts):
        since.append(ts)
        return set()

    await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=200_000.0,
        subgen=pool,
        scans=_Scans(),
        provenance=SimpleNamespace(completed_paths_since=completed_paths_since),
        pending=pending,
        coordinator=_SpyCoordinator(),
    )
    assert since == [200_000.0 - 86400]
    await pool.aclose()


def test_app_restart_hook_stamps_from_and_to_identity(app_with_stub, monkeypatch):
    async def record(**kwargs):
        return 0

    monkeypatch.setattr(worker_restart, "reconcile_worker_restart", record)
    st = app_with_stub.app.state
    old = SimpleNamespace(subarr_subgen_patch_rev="a", version="1")
    new = SimpleNamespace(subarr_subgen_patch_rev="b", version="2")
    app_with_stub.portal.call(st.subgen_watchdog._on_worker_restart, "primary", old, new, 333.0)
    assert st.subgen_restart_from == {"patch_rev": "a", "version": "1"}
    assert st.subgen_restart_to == {"patch_rev": "b", "version": "2"}


def test_app_gone_hook_calls_hand_off_with_the_shared_coordinator(app_with_stub, monkeypatch):
    calls = []

    async def record(**kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(worker_restart, "hand_off_gone_worker", record)
    st = app_with_stub.app.state
    app_with_stub.portal.call(st.subgen_watchdog._on_worker_gone, "w2")
    assert len(calls) == 1
    assert calls[0]["worker_id"] == "w2"
    assert calls[0]["coordinator"] is st.handoff_coordinator
    assert calls[0]["subgen"] is st.subgen
