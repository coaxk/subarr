"""#674 / #679: worker-aware pending-queue feeder.

Edge cases covered (each test pins one rule of the task brief):
- routing picks the lowest level eligible worker, ties by list order, and the
  primary is stored as NULL (test 1-3);
- depth and capacity are per worker; a full chosen worker is skipped with no
  spill (test 4);
- the snapshot walk continues past a skipped/unmountable job (test 5, 11, 15);
- reservations are keyed (worker, subgen path), released when that worker's
  queue lists the path, kept while that worker's read fails, and expire by age
  when next read (test 6);
- adoption checks every readable worker's own path mapping and queue, writes a
  ledger row through the app's recorder, never submits, and an adopt-recorder
  exception cannot break the tick (test 7-9, 23);
- a failed /queue read skips only that worker (test 10);
- held jobs only go to their worker; a hold for a removed worker is treated as
  unassigned; paused workers never receive jobs (test 12-14);
- one worker keeps today's call sequence, ignores the health book, and uses
  caps_provider() for capacity (test 16-18);
- multi-worker does not sweep orphans while one worker still does (test 19);
- arena in-flight counts only against the first eligible worker (test 20);
- release_inflight covers every worker or just one, each with its own mapping
  (test 21);
- submit failure marks the row error and continues without consuming a slot
  (test 22).
"""

from __future__ import annotations

import dataclasses
import time
import types

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr.pending_queue import STATUS_ERROR, STATUS_PENDING, STATUS_SUBMITTED


class _SubmitRecorder:
    def __init__(self, fail_paths=()):
        self.jobs = []
        self._fail = set(fail_paths)

    async def __call__(self, job):
        self.jobs.append(job)
        if job.canonical_path in self._fail:
            raise RuntimeError("subgen rejected")


class _RecordingFakeSubgen:
    """Legacy non-pool-aware subgen (D11): only queue(), no queue_all/workers."""

    def __init__(self):
        self.queue_calls = 0

    async def queue(self):
        self.queue_calls += 1
        return _q()


def _caps(**kw):
    from subarr.subgen_client import SubgenCapabilities

    base = dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version="v",
    )
    return dataclasses.replace(base, **kw)


def _q(queued=(), processing=()):
    return {
        "queued": [{"path": p} for p in queued],
        "processing": [{"path": p} for p in processing],
        "queued_count": len(queued),
        "processing_count": len(processing),
    }


def _queue_state(queued=(), processing=()):
    return {"queue": _q(queued, processing), "fail": False}


def _dynamic_queue_handler(state):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            if state.get("fail"):
                return httpx.Response(500, json={"detail": "queue read failed"})
            return httpx.Response(200, json=state["queue"])
        return base(req)

    return handler


def _worker(wid, level=1, **kw):
    from subarr.subgen_workers import Worker

    return Worker(wid, wid, f"http://{wid}:9000", level=level, **kw)


def _store_and_gens(tmp_path, name="feeder.db"):
    from subarr.migrate import run_migrations
    from subarr.pending_queue import PendingQueueStore
    from subarr.subgen_generations import GenerationStore

    db = tmp_path / name
    run_migrations(db)
    return PendingQueueStore(db), GenerationStore(db)


def _feeder(
    store,
    subgen,
    submit,
    *,
    target=2,
    caps=None,
    arena=None,
    worker_caps_provider=None,
    adopt_recorder=None,
    generations=None,
):
    from subarr.pending_feeder import PendingQueueFeeder

    target_provider = target if callable(target) else (lambda: target)
    return PendingQueueFeeder(
        store=store,
        subgen_provider=lambda: subgen,
        submit_job=submit,
        target_depth_provider=target_provider,
        paused_provider=lambda: False,
        caps_provider=caps if caps is not None else (lambda: None),
        arena_inflight_provider=arena if arena is not None else (lambda: 0),
        worker_caps_provider=worker_caps_provider,
        adopt_recorder=adopt_recorder,
        generations=generations,
    )


def _hold(store, job_id, worker_id):
    """#674 D2: a pending row with a non-NULL worker_id is held for it."""
    store._conn.execute(
        "UPDATE pending_queue SET worker_id = ? WHERE id = ?",
        (worker_id, job_id),
    )


def _age_submitted(store, job_id, seconds=120.0):
    store._conn.execute(
        "UPDATE pending_queue SET submitted_at = ? WHERE id = ?",
        (time.time() - seconds, job_id),
    )


@pytest.mark.asyncio
async def test_job_goes_to_lowest_level_eligible_worker(subarr_env, tmp_path):
    store, gens = _store_and_gens(tmp_path)
    gens.bump("w_b")
    gens.bump("w_b")
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    n = await _feeder(store, pool, rec, generations=gens).tick()
    assert n == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_b"
    assert row.submitted_generation == gens.get("w_b") == 2
    await pool.aclose()


@pytest.mark.asyncio
async def test_ties_broken_by_list_order(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec).tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_a"]
    assert store.get(job.id).worker_id == "w_a"
    await pool.aclose()


@pytest.mark.asyncio
async def test_primary_chosen_is_stored_as_null(subarr_env, tmp_path):
    store, gens = _store_and_gens(tmp_path)
    gens.bump("primary")
    gens.bump("primary")
    primary = _worker("primary", level=1)
    w_a = _worker("w_a", level=2)
    pool, _requests = make_pool(
        {
            "primary": (primary, ok_handler(queue=_q())),
            "w_a": (w_a, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec, generations=gens).tick() == 1
    assert rec.jobs[0].worker_id is None
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id is None
    assert row.submitted_generation == gens.get("primary") == 2
    await pool.aclose()


@pytest.mark.asyncio
async def test_depth_and_capacity_are_per_worker(subarr_env, tmp_path):
    # (a) w_b is at target depth (2 of 2): the job must NOT spill to w_a.
    store, _gens = _store_and_gens(tmp_path, "per_worker_a.db")
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q(queued=["/media/TV/x.mkv", "/media/TV/y.mkv"]))),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec, target=2).tick() == 0
    assert rec.jobs == []
    assert store.get(job.id).status == STATUS_PENDING
    await pool.aclose()

    # (b) w_b at depth 1 of 2 has room: the job is submitted to w_b.
    store_b, _gens_b = _store_and_gens(tmp_path, "per_worker_b.db")
    w_a_b = _worker("w_a", level=2)
    w_b_b = _worker("w_b", level=1)
    pool_b, _requests_b = make_pool(
        {
            "w_a": (w_a_b, ok_handler(queue=_q())),
            "w_b": (w_b_b, ok_handler(queue=_q(queued=["/media/TV/x.mkv"]))),
        }
    )
    job_b = store_b.enqueue("TV/a.mkv", source="gaps")
    rec_b = _SubmitRecorder()
    assert await _feeder(store_b, pool_b, rec_b, target=2).tick() == 1
    assert [j.worker_id for j in rec_b.jobs] == ["w_b"]
    assert store_b.get(job_b.id).worker_id == "w_b"
    await pool_b.aclose()

    # (c) w_b's caps allow 1 concurrent job and it is already processing 1:
    # depth has room, but capacity does not -> waits (no spill to w_a).
    store_c, _gens_c = _store_and_gens(tmp_path, "per_worker_c.db")
    w_a_c = _worker("w_a", level=2)
    w_b_c = _worker("w_b", level=1)
    pool_c, _requests_c = make_pool(
        {
            "w_a": (w_a_c, ok_handler(queue=_q())),
            "w_b": (w_b_c, ok_handler(queue=_q(processing=["/media/TV/busy.mkv"]))),
        }
    )
    pool_c.health.seed_caps("w_b", _caps(concurrent_transcriptions=1))
    job_c = store_c.enqueue("TV/a.mkv", source="gaps")
    rec_c = _SubmitRecorder()
    assert await _feeder(store_c, pool_c, rec_c, target=2).tick() == 0
    assert rec_c.jobs == []
    assert store_c.get(job_c.id).status == STATUS_PENDING
    await pool_c.aclose()


@pytest.mark.asyncio
async def test_second_job_goes_to_other_worker_when_first_full(subarr_env, two_libraries, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=2)
    # w_b mounts library 0 but not disk2; it is the level-1 first choice.
    w_b = _worker("w_b", level=1, path_overrides={"disk2": None})
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    j1 = store.enqueue("TV/a.mkv", source="gaps")
    j2 = store.enqueue("@disk2/Movies/b.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec, target=1).tick() == 2
    assert [j.canonical_path for j in rec.jobs] == ["TV/a.mkv", "@disk2/Movies/b.mkv"]
    assert [j.worker_id for j in rec.jobs] == ["w_b", "w_a"]
    assert store.get(j1.id).worker_id == "w_b"
    assert store.get(j2.id).worker_id == "w_a"
    await pool.aclose()


@pytest.mark.asyncio
async def test_inflight_reservation_is_per_worker_and_path(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path, "inflight_ab.db")
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2)
    state_a = _queue_state()
    state_b = _queue_state()
    pool, _requests = make_pool(
        {
            "w_a": (w_a, _dynamic_queue_handler(state_a)),
            "w_b": (w_b, _dynamic_queue_handler(state_b)),
        }
    )
    target = {"v": 1}
    rec = _SubmitRecorder()
    feeder = _feeder(store, pool, rec, target=lambda: target["v"])

    store.enqueue("TV/a.mkv", source="gaps")
    assert await feeder.tick() == 1
    assert rec.jobs[-1].worker_id == "w_a"
    assert ("w_a", "/media/TV/a.mkv") in feeder._inflight

    # Same reservation does not consume w_b's slot: a job held FOR w_b still
    # fits under w_b's own target of 1.
    job2 = store.enqueue("TV/b.mkv", source="gaps")
    _hold(store, job2.id, "w_b")
    assert await feeder.tick() == 1
    assert rec.jobs[-1].canonical_path == "TV/b.mkv"
    assert rec.jobs[-1].worker_id == "w_b"
    assert ("w_a", "/media/TV/a.mkv") in feeder._inflight
    assert ("w_b", "/media/TV/b.mkv") in feeder._inflight

    # Once w_a's queue lists the path, its reservation is released (the slot
    # is now counted by the real depth, and can be refilled).
    state_a["queue"] = _q(queued=["/media/TV/a.mkv"])
    target["v"] = 2
    store.enqueue("TV/c.mkv", source="gaps")
    assert await feeder.tick() == 1
    assert rec.jobs[-1].canonical_path == "TV/c.mkv"
    assert rec.jobs[-1].worker_id == "w_a"
    assert ("w_a", "/media/TV/a.mkv") not in feeder._inflight
    await pool.aclose()

    # A reservation for a worker whose /queue read failed this tick is kept
    # unchanged (age is not applied until that worker is read again).
    from subarr.pending_feeder import INFLIGHT_GRACE_S

    store2, _gens2 = _store_and_gens(tmp_path, "inflight_c.db")
    w_a2 = _worker("w_a", level=1)
    w_b2 = _worker("w_b", level=2)
    state_a2 = _queue_state()
    state_a2["fail"] = True
    state_b2 = _queue_state()
    pool2, _requests2 = make_pool(
        {
            "w_a": (w_a2, _dynamic_queue_handler(state_a2)),
            "w_b": (w_b2, _dynamic_queue_handler(state_b2)),
        }
    )
    feeder2 = _feeder(store2, pool2, _SubmitRecorder(), target=1)
    aged = time.monotonic() - INFLIGHT_GRACE_S - 5
    feeder2._inflight = {("w_a", "/media/TV/ghost.mkv"): aged}
    assert await feeder2.tick() == 0
    assert ("w_a", "/media/TV/ghost.mkv") in feeder2._inflight
    # Next readable tick applies the age and drops it.
    state_a2["fail"] = False
    assert await feeder2.tick() == 0
    assert ("w_a", "/media/TV/ghost.mkv") not in feeder2._inflight
    await pool2.aclose()


@pytest.mark.asyncio
async def test_adopt_checks_every_workers_queue(subarr_env, tmp_path):
    store, gens = _store_and_gens(tmp_path)
    gens.bump("w_a")
    gens.bump("w_a")
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    state_a = _queue_state(queued=["/media/TV/a.mkv"])
    pool, _requests = make_pool(
        {
            "w_a": (w_a, _dynamic_queue_handler(state_a)),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    adopted = []
    n = await _feeder(
        store,
        pool,
        rec,
        adopt_recorder=lambda j, w: adopted.append((j, w)),
        generations=gens,
    ).tick()
    assert n == 1
    assert rec.jobs == []  # no submit: the listing worker wins
    assert [(j.id, w) for j, w in adopted] == [(job.id, "w_a")]
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_a"
    assert row.submitted_generation == gens.get("w_a") == 2
    await pool.aclose()


@pytest.mark.asyncio
async def test_adopt_uses_each_workers_own_path_mapping(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    # w_b does not mount library 0 at all; it must be skipped without raising.
    w_b = _worker("w_b", level=1, path_overrides={"": None})
    w_a = _worker("w_a", level=2, path_overrides={"": "/d"})
    state_a = _queue_state(queued=["/d/TV/a.mkv"])
    pool, _requests = make_pool(
        {
            "w_b": (w_b, ok_handler(queue=_q())),
            "w_a": (w_a, _dynamic_queue_handler(state_a)),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    adopted = []
    n = await _feeder(
        store,
        pool,
        rec,
        adopt_recorder=lambda j, w: adopted.append((j, w)),
    ).tick()
    assert n == 1
    assert rec.jobs == []
    assert [w for _j, w in adopted] == ["w_a"]
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_a"
    await pool.aclose()


def test_adopt_writes_ledger_row(app_with_stub):
    from subarr.subgen_workers import Worker

    st = app_with_stub.app.state
    app_with_stub.portal.call(st.queue_feeder.stop)

    w_a = Worker("w_a", "w_a", "http://w_a:9000", level=2)
    w_b = Worker("w_b", "w_b", "http://w_b:9000", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q(queued=["/media/TV/a.mkv"]))),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    st.subgen = pool
    st.subgen_generations.bump("w_a")
    st.subgen_generations.bump("w_a")
    expected_generation = st.subgen_generations.get("w_a")

    scans_before = st.scans.list_recent()
    job = st.pending_queue.enqueue("TV/a.mkv", source="gaps")
    n = app_with_stub.portal.call(st.queue_feeder.tick)

    assert n == 1
    row = st.pending_queue.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_a"
    # The app wires its GenerationStore into the feeder (#674).
    assert row.submitted_generation == expected_generation == 2

    rows = st.provenance.query_by_path("TV/a.mkv")
    assert len(rows) == 1
    assert rows[0].worker_id == "w_a"
    assert rows[0].submitted_generation == expected_generation
    assert rows[0].scan_id is None
    assert st.scans.list_recent() == scans_before
    app_with_stub.portal.call(pool.aclose)


@pytest.mark.asyncio
async def test_failed_queue_read_on_one_worker_skips_only_that_worker(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path, "read_fail_a.db")
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    state_b = _queue_state()
    state_b["fail"] = True
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, _dynamic_queue_handler(state_b)),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec).tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_a"]
    assert store.get(job.id).worker_id == "w_a"
    await pool.aclose()

    # Both unreadable: soft return 0, no exception, row untouched.
    store2, _gens2 = _store_and_gens(tmp_path, "read_fail_b.db")
    w_a2 = _worker("w_a", level=2)
    w_b2 = _worker("w_b", level=1)
    state_a2 = _queue_state()
    state_a2["fail"] = True
    state_b2 = _queue_state()
    state_b2["fail"] = True
    pool2, _requests2 = make_pool(
        {
            "w_a": (w_a2, _dynamic_queue_handler(state_a2)),
            "w_b": (w_b2, _dynamic_queue_handler(state_b2)),
        }
    )
    job2 = store2.enqueue("TV/a.mkv", source="gaps")
    rec2 = _SubmitRecorder()
    assert await _feeder(store2, pool2, rec2).tick() == 0
    assert rec2.jobs == []
    assert store2.get(job2.id).status == STATUS_PENDING
    await pool2.aclose()


@pytest.mark.asyncio
async def test_unmountable_job_does_not_block_others(subarr_env, two_libraries, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1, path_overrides={"disk2": None})
    w_b = _worker("w_b", level=2, path_overrides={"disk2": None})
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    first = store.enqueue("@disk2/Movies/b.mkv", source="gaps")
    second = store.enqueue("TV/a.mkv", source="gaps")
    before = store.get(first.id)
    rec = _SubmitRecorder()
    n = await _feeder(store, pool, rec).tick()
    assert n == 1
    assert [j.canonical_path for j in rec.jobs] == ["TV/a.mkv"]
    assert store.get(first.id) == before
    assert store.get(second.id).status == STATUS_SUBMITTED
    await pool.aclose()


@pytest.mark.asyncio
async def test_held_job_only_goes_to_its_worker(subarr_env, tmp_path):
    from subarr.subgen_client import SubgenCapabilities

    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    _hold(store, job.id, "w_b")

    # w_b ineligible: the held job must NOT fall back to w_a.
    pool.health.record_probe("w_b", SubgenCapabilities.unreachable())
    rec = _SubmitRecorder()
    feeder = _feeder(store, pool, rec)
    assert await feeder.tick() == 0
    assert rec.jobs == []
    row = store.get(job.id)
    assert row.status == STATUS_PENDING
    assert row.worker_id == "w_b"

    # w_b eligible again: the held job goes to w_b.
    pool.health.record_probe("w_b", _caps())
    assert await feeder.tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_b"
    await pool.aclose()


@pytest.mark.asyncio
async def test_held_for_removed_worker_routes_as_unassigned(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    _hold(store, job.id, "w_gone")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec).tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w_b"
    await pool.aclose()


@pytest.mark.asyncio
async def test_paused_worker_gets_no_new_jobs(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1, state="paused")
    w_b = _worker("w_b", level=2)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec).tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    assert store.get(job.id).worker_id == "w_b"
    await pool.aclose()


@pytest.mark.asyncio
async def test_snapshot_walk_terminates_when_all_skipped(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1, path_overrides={"": None})
    w_b = _worker("w_b", level=2, path_overrides={"": None})
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    for i in range(50):
        store.enqueue(f"TV/e{i}.mkv", source="gaps")
    rec = _SubmitRecorder()
    started = time.monotonic()
    n = await _feeder(store, pool, rec, target=2).tick()
    elapsed = time.monotonic() - started
    assert n == 0
    assert rec.jobs == []
    assert elapsed < 1.0
    assert all(j.status == STATUS_PENDING for j in store.list())
    await pool.aclose()


@pytest.mark.asyncio
async def test_one_worker_call_sequence_identical(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    for i in range(5):
        store.enqueue(f"TV/e{i}.mkv", source="gaps")
    subgen = _RecordingFakeSubgen()  # only queue(), no queue_all/workers
    rec = _SubmitRecorder()
    feeder = _feeder(store, subgen, rec, target=2)

    n = await feeder.tick()
    assert n == 2
    assert subgen.queue_calls == 1  # exactly one queue read per tick
    assert [j.canonical_path for j in rec.jobs] == ["TV/e0.mkv", "TV/e1.mkv"]
    assert all(j.worker_id is None for j in rec.jobs)
    assert store.count_by_status().get(STATUS_SUBMITTED) == 2
    assert all(j.submitted_generation is None for j in store.list(status=STATUS_SUBMITTED))

    assert await feeder.tick() == 0  # reservations still fill the target
    assert subgen.queue_calls == 2
    assert len(rec.jobs) == 2


@pytest.mark.asyncio
async def test_one_worker_pool_ignores_health_book(subarr_env, tmp_path):
    from subarr.subgen_client import SubgenCapabilities

    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    pool, requests = make_pool(
        {"w_a": (w_a, ok_handler(queue=_q()))},
        eligible=False,
    )
    pool.health.record_probe("w_a", SubgenCapabilities.unreachable())
    pool.health.record_probe("w_a", SubgenCapabilities.unreachable())
    runtime = pool.health.get("w_a")
    assert runtime.consecutive_unreachable == 2
    assert runtime.last_probe_ok is False

    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    n = await _feeder(store, pool, rec, caps=lambda: None).tick()
    # One-worker pool does not consult the health book: queue read still ran
    # and the job was submitted (today's behaviour).
    assert n == 1
    assert [j.worker_id for j in rec.jobs] == ["w_a"]
    assert store.get(job.id).status == STATUS_SUBMITTED
    assert [r.url.path for r in requests["w_a"]] == ["/queue"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_one_worker_uses_caps_provider_for_capacity(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    pool, _requests = make_pool({"w_a": (w_a, ok_handler(queue=_q(processing=["/media/TV/busy.mkv"])))})
    # Health book says n=5; today's caps_provider says n=1 and one job is
    # already processing -> the caps_provider limit must win (no submit).
    pool.health.seed_caps("w_a", _caps(concurrent_transcriptions=5))
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    caps = types.SimpleNamespace(concurrent_transcriptions=1)
    n = await _feeder(store, pool, rec, target=2, caps=lambda: caps).tick()
    assert n == 0
    assert rec.jobs == []
    assert store.get(job.id).status == STATUS_PENDING
    await pool.aclose()


@pytest.mark.asyncio
async def test_multi_worker_does_not_sweep_orphans(subarr_env, tmp_path):
    # Multi-worker: an old submitted row whose path no queue lists survives.
    store, _gens = _store_and_gens(tmp_path, "sweep_multi.db")
    old = store.enqueue("TV/lost.mkv", source="gaps")
    store.mark_submitted(old.id)
    _age_submitted(store, old.id)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    assert await _feeder(store, pool, _SubmitRecorder()).tick() == 0
    assert store.get(old.id) is not None
    assert store.get(old.id).status == STATUS_SUBMITTED
    await pool.aclose()

    # One worker: today's sweep still removes it.
    store2, _gens2 = _store_and_gens(tmp_path, "sweep_single.db")
    old2 = store2.enqueue("TV/lost.mkv", source="gaps")
    store2.mark_submitted(old2.id)
    _age_submitted(store2, old2.id)
    w_c = _worker("w_c", level=1)
    pool2, _requests2 = make_pool({"w_c": (w_c, ok_handler(queue=_q()))})
    assert await _feeder(store2, pool2, _SubmitRecorder()).tick() == 0
    assert store2.get(old2.id) is None
    await pool2.aclose()


@pytest.mark.asyncio
async def test_arena_count_applies_to_first_eligible_worker_only(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    # w_a is the first eligible worker for the arena (no canonical) but does
    # not mount the job's library, so the job's candidates are [w_b].
    w_a = _worker("w_a", level=1, path_overrides={"": None})
    w_b = _worker("w_b", level=2)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    for wid in ("w_a", "w_b"):
        pool.health.seed_caps(wid, _caps(concurrent_transcriptions=1))
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    n = await _feeder(store, pool, rec, target=2, arena=lambda: 1).tick()
    assert n == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    assert store.get(job.id).worker_id == "w_b"
    await pool.aclose()


@pytest.mark.asyncio
async def test_release_inflight_path_only_releases_all_workers(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2, path_overrides={"": "/d"})
    w_c = _worker("w_c", level=3, path_overrides={"": None})
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler()),
            "w_b": (w_b, ok_handler()),
            "w_c": (w_c, ok_handler()),
        }
    )
    feeder = _feeder(store, pool, _SubmitRecorder())
    feeder._inflight = {
        ("w_a", "/media/TV/a.mkv"): 1.0,
        ("w_b", "/d/TV/a.mkv"): 2.0,
        ("w_a", "/media/TV/other.mkv"): 3.0,
    }
    feeder.release_inflight("TV/a.mkv")
    assert feeder._inflight == {("w_a", "/media/TV/other.mkv"): 3.0}
    await pool.aclose()


@pytest.mark.asyncio
async def test_release_inflight_worker_id_releases_only_that_worker(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2, path_overrides={"": "/d"})
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler()),
            "w_b": (w_b, ok_handler()),
        }
    )
    feeder = _feeder(store, pool, _SubmitRecorder())
    feeder._inflight = {
        ("w_a", "/media/TV/a.mkv"): 1.0,
        ("w_b", "/d/TV/a.mkv"): 2.0,
        ("w_a", "/media/TV/other.mkv"): 3.0,
    }
    feeder.release_inflight("TV/a.mkv", worker_id="w_a")
    assert feeder._inflight == {
        ("w_b", "/d/TV/a.mkv"): 2.0,
        ("w_a", "/media/TV/other.mkv"): 3.0,
    }
    # Releasing w_b uses w_b's own mapping, not the default one.
    feeder.release_inflight("TV/a.mkv", worker_id="w_b")
    assert feeder._inflight == {("w_a", "/media/TV/other.mkv"): 3.0}
    await pool.aclose()


@pytest.mark.asyncio
async def test_submit_failure_sets_error_and_continues_with_next_job(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=1)
    w_b = _worker("w_b", level=2)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    bad = store.enqueue("TV/bad.mkv", source="gaps")
    good = store.enqueue("TV/good.mkv", source="gaps")
    rec = _SubmitRecorder(fail_paths={"TV/bad.mkv"})
    n = await _feeder(store, pool, rec, target=1).tick()
    assert n == 1  # the failure consumed no depth slot
    assert [j.canonical_path for j in rec.jobs] == ["TV/bad.mkv", "TV/good.mkv"]
    bad_row = store.get(bad.id)
    assert bad_row.status == STATUS_ERROR
    assert bad_row.error == "subgen rejected"
    assert bad_row.submitted_at is None
    good_row = store.get(good.id)
    assert good_row.status == STATUS_SUBMITTED
    assert good_row.worker_id == "w_a"
    await pool.aclose()


@pytest.mark.asyncio
async def test_adopt_recorder_exception_does_not_break_tick(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    state_a = _queue_state(queued=["/media/TV/j1.mkv"])
    pool, _requests = make_pool(
        {
            "w_a": (w_a, _dynamic_queue_handler(state_a)),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )

    def boom(_job, _worker_id):
        raise RuntimeError("ledger down")

    j1 = store.enqueue("TV/j1.mkv", source="gaps")
    j2 = store.enqueue("TV/j2.mkv", source="gaps")
    rec = _SubmitRecorder()
    n = await _feeder(store, pool, rec, target=2, adopt_recorder=boom).tick()
    assert n == 2
    assert [j.canonical_path for j in rec.jobs] == ["TV/j2.mkv"]
    assert store.get(j1.id).status == STATUS_SUBMITTED
    assert store.get(j1.id).worker_id == "w_a"
    assert store.get(j2.id).status == STATUS_SUBMITTED
    assert store.get(j2.id).worker_id == "w_b"
    await pool.aclose()


@pytest.mark.asyncio
async def test_job_removed_mid_tick_is_not_submitted(subarr_env, tmp_path):
    # The walk awaits each submit; a row the user removes meanwhile must not
    # be sent (today's per-job next_pending() read never saw it).
    store, _gens = _store_and_gens(tmp_path)
    first = store.enqueue("TV/a.mkv", source="gaps")
    second = store.enqueue("TV/b.mkv", source="gaps")
    third = store.enqueue("TV/c.mkv", source="gaps")

    class _RemovingSubmit(_SubmitRecorder):
        async def __call__(self, job):
            await super().__call__(job)
            if job.id == first.id:
                store.remove(second.id)

    rec = _RemovingSubmit()
    n = await _feeder(store, _RecordingFakeSubgen(), rec, target=5).tick()
    assert [j.canonical_path for j in rec.jobs] == ["TV/a.mkv", "TV/c.mkv"]
    assert n == 2
    assert store.get(third.id).status == STATUS_SUBMITTED


@pytest.mark.asyncio
async def test_job_held_mid_tick_follows_its_new_hold(subarr_env, tmp_path):
    # A row re-held for another worker while the tick awaited goes only to
    # that worker, read from its current state rather than the snapshot.
    store, _gens = _store_and_gens(tmp_path)
    w_a = _worker("w_a", level=2)
    w_b = _worker("w_b", level=1)
    pool, _requests = make_pool(
        {
            "w_a": (w_a, ok_handler(queue=_q())),
            "w_b": (w_b, ok_handler(queue=_q())),
        }
    )
    first = store.enqueue("TV/a.mkv", source="gaps")
    second = store.enqueue("TV/b.mkv", source="gaps")

    class _HoldingSubmit(_SubmitRecorder):
        async def __call__(self, job):
            await super().__call__(job)
            if job.id == first.id:
                _hold(store, second.id, "w_a")

    rec = _HoldingSubmit()
    await _feeder(store, pool, rec, target=5).tick()
    assert [(j.canonical_path, j.worker_id) for j in rec.jobs] == [("TV/a.mkv", "w_b"), ("TV/b.mkv", "w_a")]
    await pool.aclose()


# ── review pins (#674): reservations, walk order, arena, adoption order ──────


def _two_worker_pool(w_a_kw=None, w_b_kw=None, a_state=None, b_state=None):
    w_a = _worker("w_a", level=2, **(w_a_kw or {}))
    w_b = _worker("w_b", level=1, **(w_b_kw or {}))
    a_state = a_state or _queue_state()
    b_state = b_state or _queue_state()
    pool, _requests = make_pool(
        {
            "w_a": (w_a, _dynamic_queue_handler(a_state)),
            "w_b": (w_b, _dynamic_queue_handler(b_state)),
        }
    )
    return pool


@pytest.mark.asyncio
async def test_release_inflight_continues_past_a_worker_that_does_not_mount(subarr_env, tmp_path):
    from subarr import paths

    store, _gens = _store_and_gens(tmp_path)
    # w_a comes first in pool order and does not mount library 0.
    pool = _two_worker_pool(w_a_kw={"path_overrides": {"": None}})
    feeder = _feeder(store, pool, _SubmitRecorder())
    sg = paths.canonical_to_subgen_batch("TV/a.mkv", pool.worker("w_b"))
    feeder._inflight[("w_b", sg)] = time.monotonic()
    feeder.release_inflight("TV/a.mkv")
    assert feeder._inflight == {}
    await pool.aclose()


@pytest.mark.asyncio
async def test_release_inflight_non_pool_subgen_releases_its_reservation(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    store.enqueue("TV/a.mkv", source="gaps")
    feeder = _feeder(store, _RecordingFakeSubgen(), _SubmitRecorder(), target=5)
    assert await feeder.tick() == 1
    assert len(feeder._inflight) == 1
    feeder.release_inflight("TV/a.mkv")
    assert feeder._inflight == {}


@pytest.mark.asyncio
async def test_reservation_of_unreadable_worker_does_not_drop_later_ones(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool = _two_worker_pool(a_state={"queue": _q(), "fail": True})
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)
    now = time.monotonic()
    # Insertion order matters: the unreadable worker's key comes first.
    feeder._inflight[("w_a", "/media/TV/x.mkv")] = now
    feeder._inflight[("w_b", "/media/TV/y.mkv")] = now
    for i in range(3):
        store.enqueue(f"TV/e{i}.mkv", source="gaps")
    # w_b: depth 0 + 1 live reservation of target 2 -> exactly one submit.
    assert await feeder.tick() == 1
    assert ("w_a", "/media/TV/x.mkv") in feeder._inflight
    assert ("w_b", "/media/TV/y.mkv") in feeder._inflight
    await pool.aclose()


@pytest.mark.asyncio
async def test_aged_reservation_does_not_drop_later_live_ones(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool = _two_worker_pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)
    now = time.monotonic()
    feeder._inflight[("w_b", "/media/TV/old.mkv")] = now - 31.0
    feeder._inflight[("w_b", "/media/TV/live.mkv")] = now
    for i in range(3):
        store.enqueue(f"TV/e{i}.mkv", source="gaps")
    assert await feeder.tick() == 1
    assert ("w_b", "/media/TV/old.mkv") not in feeder._inflight
    assert ("w_b", "/media/TV/live.mkv") in feeder._inflight
    await pool.aclose()


@pytest.mark.asyncio
async def test_reservation_released_at_exactly_the_grace(subarr_env, tmp_path, monkeypatch):
    import subarr.pending_feeder as pf

    store, _gens = _store_and_gens(tmp_path)
    monkeypatch.setattr(pf, "time", types.SimpleNamespace(monotonic=lambda: 1000.0, time=time.time))
    pool = _two_worker_pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), target=1)
    feeder._inflight[("w_b", "/media/TV/old.mkv")] = 1000.0 - pf.INFLIGHT_GRACE_S
    store.enqueue("TV/a.mkv", source="gaps")
    assert await feeder.tick() == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_reservations_count_one_each_across_ticks(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool = _two_worker_pool()
    feeder = _feeder(store, pool, _SubmitRecorder(), target=3)
    store.enqueue("TV/a.mkv", source="gaps")
    assert await feeder.tick() == 1
    for i in range(3):
        store.enqueue(f"TV/e{i}.mkv", source="gaps")
    # One unsurfaced reservation of target 3 leaves exactly two slots.
    assert await feeder.tick() == 2
    await pool.aclose()


@pytest.mark.asyncio
async def test_target_depth_zero_submits_nothing(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool = _two_worker_pool()
    store.enqueue("TV/a.mkv", source="gaps")
    assert await _feeder(store, pool, _SubmitRecorder(), target=0).tick() == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_arena_blocks_the_arena_worker_without_spill(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool = _two_worker_pool()  # w_b level 1 = first eligible = arena worker
    for wid in ("w_a", "w_b"):
        pool.health.seed_caps(wid, _caps(concurrent_transcriptions=1))
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec, target=2, arena=lambda: 1).tick() == 0
    assert rec.jobs == []
    assert store.get(job.id).status == STATUS_PENDING
    assert await _feeder(store, pool, rec, target=2, arena=lambda: 0).tick() == 1
    assert [j.worker_id for j in rec.jobs] == ["w_b"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_full_chosen_worker_does_not_stop_the_walk(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    # w_b (level 1) is at depth 2 of 2; w_a has room.
    pool = _two_worker_pool(b_state=_queue_state(queued=["/media/TV/q1.mkv", "/media/TV/q2.mkv"]))
    first = store.enqueue("TV/a.mkv", source="gaps")
    second = store.enqueue("TV/b.mkv", source="gaps")
    _hold(store, second.id, "w_a")
    rec = _SubmitRecorder()
    assert await _feeder(store, pool, rec, target=2).tick() == 1
    assert [(j.canonical_path, j.worker_id) for j in rec.jobs] == [("TV/b.mkv", "w_a")]
    assert store.get(first.id).status == STATUS_PENDING
    await pool.aclose()


@pytest.mark.asyncio
async def test_adopt_finds_a_listing_worker_later_in_pool_order(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    # Pool order is w_a then w_b; only w_b lists the path.
    pool = _two_worker_pool(b_state=_queue_state(queued=["/media/TV/a.mkv"]))
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    adopted = []
    n = await _feeder(store, pool, rec, target=5, adopt_recorder=lambda j, w: adopted.append(w)).tick()
    assert n == 1
    assert rec.jobs == []
    assert adopted == ["w_b"]
    assert store.get(job.id).worker_id == "w_b"
    await pool.aclose()
