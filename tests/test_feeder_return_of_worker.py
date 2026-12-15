"""#674 / #679: the returning-worker duplicate reconciliation step in the feeder.

Edge cases covered (each test pins one rule of the task brief):
- a pending row handed off from a returning worker that lists it is re-adopted
  as submitted to that worker, keeping handoff_count/handed_off_from, writing
  the current generation, recording the adopt, and sending no cancel (test 1);
- re-adoption happens regardless of capacity or health eligibility (test 2);
- a row now submitted to another worker has the returning worker's stale copy
  cancelled exactly once, using that worker's own listed path, and the row is
  left untouched (test 3, 4);
- cancellation is gated on the worker's queue_cancel cap, is attempted once
  even when refused or failing, and errors are swallowed (test 5, 6, 7);
- a path with no active row, or an error row, is never cancelled (test 8);
- a held job returns only to its worker: re-adopted if listed, otherwise
  submitted by the normal walk to that worker alone (test 9);
- a literal "primary" hold is re-adopted with worker_id stored NULL (test 10);
- a row submitted to the listing worker itself is left completely alone
  (test 11);
- a pending row not handed off from / held for the listing worker is left to
  the walk (test 12);
- a released hold for a non-mounting worker whose queue read fails stays
  pending and unassigned, not errored (test 13);
- single-worker pools and non-pool-aware subgen objects never reconcile at all
  (test 14);
- a reconcile exception is logged and does not stop the tick's normal submit
  (test 15).
"""

from __future__ import annotations

import dataclasses

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr.pending_queue import STATUS_ERROR, STATUS_PENDING, STATUS_SUBMITTED


class _SubmitRecorder:
    def __init__(self):
        self.jobs = []

    async def __call__(self, job):
        self.jobs.append(job)


class _LegacyFakeSubgen:
    """Non-pool-aware subgen (D11): only queue(), no queue_all/workers/cancel."""

    def __init__(self, queue=None):
        self._queue = queue or _q()
        self.queue_calls = 0
        self.cancel_calls = 0

    async def queue(self):
        self.queue_calls += 1
        return self._queue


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


def _state(queued=(), processing=(), *, fail=False, **kw):
    state = {"queue": _q(queued, processing), "fail": fail}
    state.update(kw)
    return state


def _handler(state, cancel_calls):
    """Answer /queue from `state` and record /queue/cancel requests."""

    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            if state.get("fail"):
                return httpx.Response(500, json={"detail": "queue read failed"})
            return httpx.Response(200, json=state["queue"])
        if req.method == "POST" and req.url.path == "/queue/cancel":
            cancel_calls.append(req)
            if state.get("cancel_raise"):
                raise RuntimeError("cancel transport failed")
            status = state.get("cancel_status", 200)
            body = state.get("cancel_body", {"cancelled": True})
            return httpx.Response(status, json=body)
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
        caps_provider=lambda: None,
        arena_inflight_provider=lambda: 0,
        adopt_recorder=adopt_recorder,
        generations=generations,
    )


def _set_row(
    store,
    job_id,
    *,
    status=STATUS_PENDING,
    worker_id=None,
    handed_off_from=None,
    handoff_count=0,
):
    store._conn.execute(
        "UPDATE pending_queue SET status = ?, worker_id = ?, handed_off_from = ?, handoff_count = ? "
        "WHERE id = ?",
        (status, worker_id, handed_off_from, handoff_count, job_id),
    )


def _mark_handed_off_from(store, job_id, worker_id):
    """The row was handed off from `worker_id` and later resubmitted elsewhere."""
    store._conn.execute("UPDATE pending_queue SET handed_off_from = ? WHERE id = ?", (worker_id, job_id))


def _pool(*, primary_state=None, w2_state=None, primary_kw=None, w2_kw=None):
    primary = _worker("primary", level=1, **(primary_kw or {}))
    w2 = _worker("w2", level=2, **(w2_kw or {}))
    cancels = {"primary": [], "w2": []}
    p_state = primary_state if primary_state is not None else _state()
    b_state = w2_state if w2_state is not None else _state()
    pool, requests = make_pool(
        {
            "primary": (primary, _handler(p_state, cancels["primary"])),
            "w2": (w2, _handler(b_state, cancels["w2"])),
        }
    )
    return pool, cancels, requests


def _cancel_paths(reqs):
    return [r.url.params.get("path") for r in reqs]


@pytest.mark.asyncio
async def test_return_when_job_pending_readopts(subarr_env, tmp_path):
    store, gens = _store_and_gens(tmp_path)
    gens.bump("w2")
    gens.bump("w2")
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, handed_off_from="w2", handoff_count=1)

    rec = _SubmitRecorder()
    adopted = []
    feeder = _feeder(
        store,
        pool,
        rec,
        target=0,  # keeps the normal walk out of it: pins the reconcile step
        adopt_recorder=lambda j, w: adopted.append((j, w)),
        generations=gens,
    )
    assert await feeder.tick() == 0

    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w2"
    assert row.submitted_generation == gens.get("w2") == 2
    assert row.handoff_count == 1
    assert row.handed_off_from == "w2"
    assert [(j.id, w) for j, w in adopted] == [(job.id, "w2")]
    assert rec.jobs == []
    assert cancels["w2"] == []
    assert cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_return_readopts_even_when_worker_has_no_room(subarr_env, tmp_path):
    from subarr.subgen_client import SubgenCapabilities

    store, gens = _store_and_gens(tmp_path)
    gens.bump("w2")
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv", "/media/TV/other.mkv"]))
    # w2 is at full depth (target 1) and not health-eligible.
    pool.health.record_probe("w2", SubgenCapabilities.unreachable())
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, handed_off_from="w2", handoff_count=1)
    rec = _SubmitRecorder()
    adopted = []
    feeder = _feeder(
        store,
        pool,
        rec,
        target=1,
        adopt_recorder=lambda j, w: adopted.append((j, w)),
        generations=gens,
    )
    assert await feeder.tick() == 0

    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w2"
    assert row.submitted_generation == gens.get("w2") == 1
    assert [(j.id, w) for j, w in adopted] == [(job.id, "w2")]
    assert rec.jobs == []
    assert cancels["w2"] == []
    assert cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_return_when_job_submitted_elsewhere_cancels_on_original(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(
        primary_state=_state(queued=["/media/TV/a.mkv"]),
        w2_state=_state(queued=["/media/TV/a.mkv"]),
    )
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None, generation=None)
    _mark_handed_off_from(store, job.id, "w2")
    before = store.get(job.id)
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    for _ in range(3):
        assert await feeder.tick() == 0

    assert len(cancels["w2"]) == 1
    assert _cancel_paths(cancels["w2"]) == ["/media/TV/a.mkv"]
    assert cancels["primary"] == []
    assert store.get(job.id) == before
    await pool.aclose()


@pytest.mark.asyncio
async def test_cancel_uses_the_listing_workers_own_path(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(
        w2_state=_state(queued=["/d/TV/a.mkv"]),
        w2_kw={"path_overrides": {"": "/d"}},
    )
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    _mark_handed_off_from(store, job.id, "w2")
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    assert await feeder.tick() == 0

    assert _cancel_paths(cancels["w2"]) == ["/d/TV/a.mkv"]
    assert cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_cancel_not_sent_without_queue_cancel_cap(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    pool.health.seed_caps("w2", _caps(queue_cancel=False))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    _mark_handed_off_from(store, job.id, "w2")
    before = store.get(job.id)
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    assert await feeder.tick() == 0
    assert cancels["w2"] == []
    assert store.get(job.id) == before

    # Even if the cap appears later, the attempt was already spent.
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    assert await feeder.tick() == 0
    assert cancels["w2"] == []
    assert store.get(job.id) == before
    await pool.aclose()


@pytest.mark.asyncio
async def test_cancel_refused_is_not_retried(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(
        w2_state=_state(
            queued=["/media/TV/a.mkv"],
            cancel_body={"cancelled": False, "reason": "processing"},
        )
    )
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    _mark_handed_off_from(store, job.id, "w2")
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    for _ in range(3):
        assert await feeder.tick() == 0

    assert len(cancels["w2"]) == 1
    assert _cancel_paths(cancels["w2"]) == ["/media/TV/a.mkv"]
    assert store.get(job.id).status == STATUS_SUBMITTED
    await pool.aclose()


@pytest.mark.asyncio
async def test_cancel_error_is_swallowed_and_not_retried(subarr_env, tmp_path):
    async def run_variant(name, extra_state):
        store, _gens = _store_and_gens(tmp_path, f"cancel_err_{name}.db")
        pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"], **extra_state))
        pool.health.seed_caps("w2", _caps(queue_cancel=True))
        job = store.enqueue("TV/a.mkv", source="gaps")
        store.mark_submitted(job.id, worker_id=None)
        _mark_handed_off_from(store, job.id, "w2")
        feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

        for _ in range(2):
            assert await feeder.tick() == 0
        assert len(cancels["w2"]) == 1
        assert store.get(job.id).status == STATUS_SUBMITTED
        await pool.aclose()

    await run_variant("http500", {"cancel_status": 500})
    await run_variant("raises", {"cancel_raise": True})


@pytest.mark.asyncio
async def test_foreign_item_never_cancelled(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/foreign.mkv", "/media/TV/bad.mkv"]))
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    bad = store.enqueue("TV/bad.mkv", source="gaps")
    store.set_status(bad.id, STATUS_ERROR, error="failed")
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    for _ in range(2):
        assert await feeder.tick() == 0

    assert cancels["w2"] == []
    assert cancels["primary"] == []
    assert feeder._cancel_tried == set()
    assert store.get(bad.id).status == STATUS_ERROR
    await pool.aclose()


@pytest.mark.asyncio
async def test_held_job_returns_to_its_worker(subarr_env, tmp_path):
    # (a) w2 is back and lists the held job -> re-adopted to w2.
    store, gens = _store_and_gens(tmp_path, "held_listed.db")
    gens.bump("w2")
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, worker_id="w2", handed_off_from=None, handoff_count=0)
    rec = _SubmitRecorder()
    adopted = []
    feeder = _feeder(
        store,
        pool,
        rec,
        target=0,  # keeps the normal walk out of it: pins the reconcile step
        adopt_recorder=lambda j, w: adopted.append((j, w)),
        generations=gens,
    )
    assert await feeder.tick() == 0
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w2"
    assert row.submitted_generation == gens.get("w2") == 1
    assert row.handed_off_from is None
    assert [(j.id, w) for j, w in adopted] == [(job.id, "w2")]
    assert rec.jobs == []
    assert cancels["w2"] == [] and cancels["primary"] == []
    await pool.aclose()

    # (b) w2 is back and eligible but does NOT list it: the walk submits it to
    # w2 only (primary is the lower-level worker and would otherwise win).
    store2, _gens2 = _store_and_gens(tmp_path, "held_unlisted.db")
    pool2, cancels2, _requests2 = _pool()
    job2 = store2.enqueue("TV/a.mkv", source="gaps")
    _set_row(store2, job2.id, worker_id="w2", handed_off_from=None, handoff_count=0)
    rec2 = _SubmitRecorder()
    feeder2 = _feeder(store2, pool2, rec2, target=2)
    assert await feeder2.tick() == 1
    assert [(j.canonical_path, j.worker_id) for j in rec2.jobs] == [("TV/a.mkv", "w2")]
    row2 = store2.get(job2.id)
    assert row2.status == STATUS_SUBMITTED
    assert row2.worker_id == "w2"
    assert cancels2["w2"] == [] and cancels2["primary"] == []
    await pool2.aclose()


@pytest.mark.asyncio
async def test_held_for_primary_literal(subarr_env, tmp_path):
    store, gens = _store_and_gens(tmp_path)
    gens.bump("primary")
    pool, cancels, _requests = _pool(primary_state=_state(queued=["/media/TV/a.mkv"]))
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, worker_id="primary", handed_off_from=None, handoff_count=0)
    rec = _SubmitRecorder()
    adopted = []
    feeder = _feeder(
        store,
        pool,
        rec,
        target=0,  # keeps the normal walk out of it: pins the reconcile step
        adopt_recorder=lambda j, w: adopted.append((j, w)),
        generations=gens,
    )
    assert await feeder.tick() == 0
    row = store.get(job.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id is None  # primary is stored as NULL (D1)
    assert row.submitted_generation == gens.get("primary") == 1
    assert [(j.id, w) for j, w in adopted] == [(job.id, "primary")]
    assert rec.jobs == []
    assert cancels["w2"] == [] and cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_submitted_to_same_worker_is_left_alone(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id="w2", generation=7)
    before = store.get(job.id)
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    for _ in range(2):
        assert await feeder.tick() == 0

    assert store.get(job.id) == before
    assert store.get(job.id).status == STATUS_SUBMITTED
    assert store.get(job.id).worker_id == "w2"
    assert store.get(job.id).submitted_generation == 7
    assert cancels["w2"] == []
    assert feeder._cancel_tried == set()
    await pool.aclose()


@pytest.mark.asyncio
async def test_pending_not_from_this_worker_is_left_to_the_walk(subarr_env, tmp_path):
    from subarr import pending_feeder as pf

    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, handed_off_from="primary", handoff_count=1)
    rec = _SubmitRecorder()
    adopted = []
    feeder = _feeder(store, pool, rec, target=2, adopt_recorder=lambda j, w: adopted.append((j, w)))

    # Call the reconcile step directly with prepared inputs; the normal walk
    # would adopt this job, but this step alone must not.
    readable = {"primary": _q(), "w2": _q(queued=["/media/TV/a.mkv"])}
    paths_by_worker = {w: pf._subgen_paths(q) for w, q in readable.items()}
    worker_by_id = {w.id: w for w in pool.workers}
    await feeder._reconcile_duplicates(pool, readable, paths_by_worker, worker_by_id)

    row = store.get(job.id)
    assert row.status == STATUS_PENDING
    assert row.worker_id is None
    assert row.handed_off_from == "primary"
    assert row.handoff_count == 1
    assert row.submitted_generation is None
    assert adopted == []
    assert rec.jobs == []
    assert feeder._cancel_tried == set()
    assert cancels["w2"] == [] and cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_hand_off_now_without_mounting_worker_stays_pending(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, _cancels, _requests = _pool(
        primary_kw={"path_overrides": {"": None}},
        w2_state=_state(fail=True),
    )
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, worker_id="w2", handed_off_from=None, handoff_count=0)
    assert store.release_hold(job.id) is True
    released = store.get(job.id)
    assert released.status == STATUS_PENDING and released.worker_id is None

    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)
    assert await feeder.tick() == 0

    row = store.get(job.id)
    assert row.status == STATUS_PENDING
    assert row.worker_id is None
    assert row.error is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_worker_never_reconciles(subarr_env, tmp_path, monkeypatch):
    calls = []

    async def sentinel(*_args, **_kwargs):
        calls.append("called")
        raise AssertionError("_reconcile_duplicates must not run for one worker")

    # One-worker pool.
    store, _gens = _store_and_gens(tmp_path, "single_pool.db")
    w_only = _worker("w2", level=1)
    cancels = {"w2": []}
    pool, requests = make_pool(
        {
            "w2": (
                w_only,
                _handler(_state(queued=["/media/TV/a.mkv", "/media/TV/b.mkv"]), cancels["w2"]),
            )
        }
    )
    # Make a cancel possible so the test would fail if reconcile ran.
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    pending = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, pending.id, handed_off_from="w2", handoff_count=1)
    submitted = store.enqueue("TV/b.mkv", source="gaps")
    store.mark_submitted(submitted.id, worker_id=None)
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)
    monkeypatch.setattr(feeder, "_reconcile_duplicates", sentinel)

    await feeder.tick()

    assert calls == []
    assert cancels["w2"] == []
    assert not any(r.method == "POST" and r.url.path == "/queue/cancel" for r in requests["w2"])
    await pool.aclose()

    # Non-pool-aware subgen object.
    store2, _gens2 = _store_and_gens(tmp_path, "single_fake.db")
    fake = _LegacyFakeSubgen(_q(queued=["/media/TV/a.mkv", "/media/TV/b.mkv"]))
    pending2 = store2.enqueue("TV/a.mkv", source="gaps")
    _set_row(store2, pending2.id, handed_off_from="w2", handoff_count=1)
    submitted2 = store2.enqueue("TV/b.mkv", source="gaps")
    store2.mark_submitted(submitted2.id, worker_id=None)
    feeder2 = _feeder(store2, fake, _SubmitRecorder(), target=2)
    monkeypatch.setattr(feeder2, "_reconcile_duplicates", sentinel)

    await feeder2.tick()

    assert calls == []
    assert fake.cancel_calls == 0


@pytest.mark.asyncio
async def test_reconcile_exception_does_not_break_tick(subarr_env, tmp_path, monkeypatch):
    store, _gens = _store_and_gens(tmp_path)
    pool, _cancels, _requests = _pool()
    job = store.enqueue("TV/a.mkv", source="gaps")
    rec = _SubmitRecorder()
    feeder = _feeder(store, pool, rec, target=2)

    calls = []

    async def boom(*_args, **_kwargs):
        calls.append("boom")
        raise RuntimeError("reconcile exploded")

    monkeypatch.setattr(feeder, "_reconcile_duplicates", boom)
    assert await feeder.tick() == 1
    assert calls == ["boom"]
    assert [j.canonical_path for j in rec.jobs] == ["TV/a.mkv"]
    assert store.get(job.id).status == STATUS_SUBMITTED
    await pool.aclose()


@pytest.mark.asyncio
async def test_foreign_duplicate_of_our_submitted_job_is_not_cancelled(subarr_env, tmp_path):
    # Our row runs on primary and was never handed off from w2, so the copy w2
    # lists was queued by some other producer: not ours to cancel.
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_state=_state(queued=["/media/TV/a.mkv"]))
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    assert await feeder.tick() == 0

    assert cancels["w2"] == []
    assert cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_cancel_only_on_the_worker_it_was_handed_off_from(subarr_env, tmp_path):
    # Handed off from w2, now on primary; a third worker w3 also lists it
    # (foreign) -> only w2 gets the cancel.
    store, _gens = _store_and_gens(tmp_path)
    cancels = {"primary": [], "w2": [], "w3": []}
    specs = {}
    for wid, level in (("primary", 1), ("w2", 2), ("w3", 3)):
        queued = [] if wid == "primary" else ["/media/TV/a.mkv"]
        specs[wid] = (_worker(wid, level=level), _handler(_state(queued=queued), cancels[wid]))
    pool, _requests = make_pool(specs)
    for wid in ("w2", "w3"):
        pool.health.seed_caps(wid, _caps(queue_cancel=True))
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    _mark_handed_off_from(store, job.id, "w2")
    feeder = _feeder(store, pool, _SubmitRecorder(), target=2)

    assert await feeder.tick() == 0

    assert _cancel_paths(cancels["w2"]) == ["/media/TV/a.mkv"]
    assert cancels["w3"] == []
    assert cancels["primary"] == []
    await pool.aclose()


# ── one reconcile call, several rows (direct calls isolate this step from the walk) ──


async def _reconcile(feeder, pool, listed):
    """Run only the reconcile step with each worker listing `listed[wid]`."""
    from subarr import pending_feeder as pf

    readable = {w.id: _q(queued=listed.get(w.id, [])) for w in pool.workers}
    paths_by_worker = {w: pf._subgen_paths(q) for w, q in readable.items()}
    await feeder._reconcile_duplicates(pool, readable, paths_by_worker, {w.id: w for w in pool.workers})


@pytest.mark.asyncio
async def test_one_call_reaches_rows_after_skipped_ones(subarr_env, two_libraries, tmp_path):
    # Rows the worker cannot mount, does not list, or already handled must be
    # skipped one by one, never end that worker's pass.
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool(w2_kw={"path_overrides": {"disk2": None}})
    d = store.enqueue("@disk2/Movies/d.mkv", source="gaps")  # w2 cannot mount
    x = store.enqueue("TV/x.mkv", source="gaps")  # primary's, re-adopted first
    y = store.enqueue("TV/y.mkv", source="gaps")  # w2 does not list it
    z = store.enqueue("TV/z.mkv", source="gaps")  # w2's, must still be reached
    _set_row(store, d.id, handed_off_from="w2", handoff_count=1)
    _set_row(store, x.id, handed_off_from="primary", handoff_count=1)
    _set_row(store, y.id, handed_off_from="w2", handoff_count=1)
    _set_row(store, z.id, handed_off_from="w2", handoff_count=1)
    feeder = _feeder(store, pool, _SubmitRecorder())

    await _reconcile(
        feeder, pool, {"primary": ["/media/TV/x.mkv"], "w2": ["/media/TV/x.mkv", "/media/TV/z.mkv"]}
    )

    assert store.get(d.id).status == STATUS_PENDING
    assert (store.get(x.id).status, store.get(x.id).worker_id) == (STATUS_SUBMITTED, None)
    assert store.get(y.id).status == STATUS_PENDING
    assert (store.get(z.id).status, store.get(z.id).worker_id) == (STATUS_SUBMITTED, "w2")
    assert cancels["w2"] == [] and cancels["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_unheld_row_from_another_worker_is_not_readopted_by_primary(subarr_env, tmp_path):
    # worker_id NULL is "not held", never "held for primary".
    store, _gens = _store_and_gens(tmp_path)
    pool, _cancels, _requests = _pool()
    job = store.enqueue("TV/a.mkv", source="gaps")
    _set_row(store, job.id, handed_off_from="w2", handoff_count=1)
    feeder = _feeder(store, pool, _SubmitRecorder())

    await _reconcile(feeder, pool, {"primary": ["/media/TV/a.mkv"]})

    row = store.get(job.id)
    assert (row.status, row.worker_id) == (STATUS_PENDING, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_row_is_readopted_at_most_once_per_call(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, _cancels, _requests = _pool()
    job = store.enqueue("TV/a.mkv", source="gaps")
    # Held for w2 AND handed off from primary; both list it. The first worker
    # in pool order (primary) takes it and w2 must not take it back.
    _set_row(store, job.id, worker_id="w2", handed_off_from="primary", handoff_count=1)
    adopted = []
    feeder = _feeder(store, pool, _SubmitRecorder(), adopt_recorder=lambda j, w: adopted.append(w))

    await _reconcile(feeder, pool, {"primary": ["/media/TV/a.mkv"], "w2": ["/media/TV/a.mkv"]})

    row = store.get(job.id)
    assert (row.status, row.worker_id) == (STATUS_SUBMITTED, None)
    assert adopted == ["primary"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_tried_cancel_does_not_hide_a_new_duplicate(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool()
    pool.health.seed_caps("w2", _caps(queue_cancel=True))
    a = store.enqueue("TV/a.mkv", source="gaps")
    b = store.enqueue("TV/b.mkv", source="gaps")
    for job in (a, b):
        store.mark_submitted(job.id, worker_id=None)
        _mark_handed_off_from(store, job.id, "w2")
    feeder = _feeder(store, pool, _SubmitRecorder())

    await _reconcile(feeder, pool, {"w2": ["/media/TV/a.mkv"]})
    await _reconcile(feeder, pool, {"w2": ["/media/TV/a.mkv", "/media/TV/b.mkv"]})

    assert _cancel_paths(cancels["w2"]) == ["/media/TV/a.mkv", "/media/TV/b.mkv"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_unknown_caps_send_no_cancel(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool()
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id, worker_id=None)
    _mark_handed_off_from(store, job.id, "w2")
    feeder = _feeder(store, pool, _SubmitRecorder())
    feeder._worker_caps_provider = lambda _wid: None  # never probed

    await _reconcile(feeder, pool, {"w2": ["/media/TV/a.mkv"]})

    assert cancels["w2"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_missing_cancel_cap_does_not_stop_readopting_later_rows(subarr_env, tmp_path):
    store, _gens = _store_and_gens(tmp_path)
    pool, cancels, _requests = _pool()
    pool.health.seed_caps("w2", _caps(queue_cancel=False))
    a = store.enqueue("TV/a.mkv", source="gaps")  # now on primary, w2 cannot cancel
    b = store.enqueue("TV/b.mkv", source="gaps")  # still pending, w2 keeps it
    store.mark_submitted(a.id, worker_id=None)
    _mark_handed_off_from(store, a.id, "w2")
    _set_row(store, b.id, handed_off_from="w2", handoff_count=1)
    feeder = _feeder(store, pool, _SubmitRecorder())

    await _reconcile(feeder, pool, {"w2": ["/media/TV/a.mkv", "/media/TV/b.mkv"]})

    assert cancels["w2"] == []
    assert (store.get(b.id).status, store.get(b.id).worker_id) == (STATUS_SUBMITTED, "w2")
    await pool.aclose()
