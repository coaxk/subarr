# #674 / #679: worker state control (pause, resume, disable/drain, stop now, remove).
#
# Edge cases covered:
# 1. pause keeps submitted jobs (no hand-off) and the feeder routes new work to
# the primary only;
# 2. resume (paused -> active) lets the feeder submit a held job to that worker;
# 3. disabling a worker with submitted jobs enters draining, drain_status = 3;
# 4. disabling an idle worker disables at once and releases its held row;
# 5. drain tick cancels only queued (not processing) jobs, count=False, closes
# their ledger rows and leaves processing on the worker;
# 6. drain tick without queue_cancel capability makes no cancel request;
# 7. a refused/failed cancel leaves that row on the worker while another queued
# row's cancel still hands off;
# 8. drain tick completes to disabled when no submitted/held rows remain;
# 9. drain tick skips a worker whose queue is absent from the dict or unreadable;
# 10. drain tick skips folder jobs and unmappable jobs;
# 11. drain tick with no draining worker makes no calls and returns False;
# 12. stop now hands off all submitted jobs (processing included, count=False)
# even when its cancel is refused;
# 13. stop now still moves everything when cancel raises;
# 14. the last enabled worker (including the primary) cannot be disabled/stopped;
# 15. the primary cannot be disabled when the only other worker is draining;
# 16. the primary can be disabled while another worker is active;
# 17. remove with submitted or held jobs becomes draining, remove_when_drained;
# 18. remove without jobs deletes, forgets the generation and drops health;
# 19. remove refuses the primary;
# 20. drain completion of remove_when_drained deletes instead of disabling;
# 21. hand-off without a mounting worker stays pending/unassigned, never errored;
# 22. re-enable drops stale health, probes, and swallows probe failures;
# 23. set_state to the current state is a no-op (no replace/change/probe);
# 24. set_state rejects draining/unknown strings and unknown ids;
# 25. setting active on a draining worker clears remove_when_drained;
# 26. feeder calls drain_tick only in multi mode, honors True and continues on
# errors (never for one enabled worker or a non-pool-aware subgen);
# 27. app wiring exposes worker_control on the feeder and rebuilds/closes pools.

from __future__ import annotations

import dataclasses
import logging
import sqlite3

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr import (
    pending_feeder,
    pending_queue,
    provenance,
    subgen_generations,
    subgen_handoff,
    subgen_health,
    subgen_worker_control,
    subgen_workers,
)
from subarr.migrate import run_migrations

STATUS_PENDING = "pending"
STATUS_SUBMITTED = "submitted"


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


def _worker(
    wid,
    *,
    state="active",
    level=1,
    path_overrides=None,
    remove_when_drained=False,
    offline_policy="hand_off",
):
    return subgen_workers.Worker(
        id=wid,
        name="subgen" if wid == "primary" else wid,
        url="http://primary:9000" if wid == "primary" else f"http://{wid}:9000",
        state=state,
        level=level,
        offline_policy=offline_policy,
        path_overrides=dict(path_overrides or {}),
        remove_when_drained=remove_when_drained,
    )


def _handler(*, queued=(), processing=(), cancel=None, queue_status=200):
    base = ok_handler(queue={"queued": [], "processing": []})

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            if queue_status != 200:
                return httpx.Response(queue_status, json={"detail": "queue failed"})
            return httpx.Response(
                200,
                json={
                    "queued": [{"path": p} for p in queued],
                    "processing": [{"path": p} for p in processing],
                    "queued_count": len(queued),
                    "processing_count": len(processing),
                },
            )
        if req.method == "POST" and req.url.path == "/queue/cancel":
            path = req.url.params.get("path")
            if cancel is None:
                return httpx.Response(200, json={"cancelled": True})
            if callable(cancel):
                return cancel(path)
            return httpx.Response(200, json=cancel)
        return base(req)

    return handler


class _FakeRegistry:
    def __init__(self, workers, primary_url="http://primary:9000"):
        self._workers = tuple(workers)
        self.primary_url = primary_url
        self.replaces = 0

    @property
    def workers(self):
        return self._workers

    def get(self, worker_id):
        for w in self._workers:
            if w.id == worker_id:
                return w
        raise KeyError(worker_id)

    def replace(self, workers):
        validated = subgen_workers.parse_workers(
            [subgen_workers.worker_to_dict(w) for w in workers],
            primary_url=self.primary_url,
        )
        self._workers = tuple(validated)
        self.replaces += 1


class _SubmitRecorder:
    def __init__(self):
        self.jobs = []

    async def __call__(self, job):
        self.jobs.append(job)


class _Harness:
    def __init__(self, tmp_path, workers, *, handlers=None, name="worker_control.db"):
        self.db = tmp_path / name
        run_migrations(self.db)
        self.pending = pending_queue.PendingQueueStore(self.db)
        self.provenance = provenance.ProvenanceStore(self.db)
        self.gens = subgen_generations.GenerationStore(self.db)
        self.registry = _FakeRegistry(workers)
        self.handlers = dict(handlers or {})
        self.health = subgen_health.WorkerHealthBook()
        for w in workers:
            self.health.record_probe(w.id, _caps())
        self.on_pool_change_calls = 0
        self.pools = []
        self.pool = None
        self.requests = {}
        self.request_log = {w.id: [] for w in workers}
        self._build_pool()
        self.coordinator = subgen_handoff.HandoffCoordinator(
            db_path=self.db,
            pending=self.pending,
            pool=self.pool,
            registry=self.registry,
            generations=self.gens,
        )
        self.control = subgen_worker_control.WorkerControl(
            registry=self.registry,
            pool_provider=lambda: self.pool,
            pending=self.pending,
            coordinator=self.coordinator,
            on_pool_change=self._on_pool_change,
        )

    def _build_pool(self):
        specs = {}
        for w in self.registry.workers:
            handler = self.handlers.get(w.id) or _handler()

            def recording(req: httpx.Request, _wid=w.id, _handler=handler) -> httpx.Response:
                self.request_log.setdefault(_wid, []).append(req)
                return _handler(req)

            specs[w.id] = (w, recording)
        pool, requests = make_pool(specs, health=self.health, generations=self.gens, eligible=False)
        self.pool = pool
        self.requests = requests
        self.pools.append(pool)
        if getattr(self, "coordinator", None) is not None:
            self.coordinator.pool = pool

    async def _on_pool_change(self):
        self.on_pool_change_calls += 1
        self._build_pool()

    def set_caps(self, worker_id, **kw):
        self.health.record_probe(worker_id, _caps(**kw))

    def set_probe_now(self, fn):
        self.control._probe_now = fn

    def _exec(self, sql, params=()):
        conn = sqlite3.connect(str(self.db))
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    def fetchone(self, sql, params=()):
        conn = sqlite3.connect(str(self.db))
        row = conn.execute(sql, params).fetchone()
        conn.close()
        return row

    def submit(self, path, worker="w2", *, handoff_count=0, generation=1):
        job = self.pending.enqueue(path, source="manual")
        self.pending.mark_submitted(
            job.id,
            worker_id=subgen_workers.storage_worker_id(worker),
            generation=generation,
        )
        if handoff_count:
            self._exec(
                "UPDATE pending_queue SET handoff_count = ? WHERE id = ?",
                (handoff_count, job.id),
            )
        return self.pending.get(job.id)

    def hold(self, path, worker="w2", *, handoff_count=0):
        job = self.pending.enqueue(path, source="manual")
        self._exec(
            "UPDATE pending_queue SET worker_id = ?, handoff_count = ? WHERE id = ?",
            (worker, handoff_count, job.id),
        )
        return self.pending.get(job.id)

    async def aclose(self):
        for pool in self.pools:
            await pool.aclose()


def _feeder(h, rec, worker_control=None, *, target=2, subgen=None):
    return pending_feeder.PendingQueueFeeder(
        store=h.pending,
        subgen_provider=(lambda: subgen) if subgen is not None else (lambda: h.pool),
        submit_job=rec,
        target_depth_provider=lambda: target,
        paused_provider=lambda: False,
        caps_provider=lambda: None,
        arena_inflight_provider=lambda: 0,
        worker_caps_provider=lambda wid: h.pool.caps(wid),
        generations=h.gens,
        handoff_coordinator=h.coordinator,
        worker_control=worker_control,
    )


# ── 1. pause ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pause_keeps_submitted_jobs_and_feeder_uses_primary(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        a = h.submit("TV/Show/a.mkv", "w2")
        b = h.submit("TV/Show/b.mkv", "w2")
        ledger_a = h.provenance.record(canonical_path="TV/Show/a.mkv", scan_id=None)
        ledger_b = h.provenance.record(canonical_path="TV/Show/b.mkv", scan_id=None)

        w = await h.control.set_state("w2", "paused")
        assert w.state == "paused"
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1

        for jid in (a.id, b.id):
            row = h.pending.get(jid)
            assert row.status == STATUS_SUBMITTED
            assert row.worker_id == "w2"
            assert row.handed_off_from is None
            assert row.handoff_count == 0
        for ledger_id in (ledger_a, ledger_b):
            completed, outcome = h.fetchone(
                "SELECT completed_at, outcome FROM subs_generated WHERE id = ?",
                (ledger_id,),
            )
            assert completed is None and outcome is None

        new = h.pending.enqueue("TV/Show/new.mkv", source="manual")
        rec = _SubmitRecorder()
        n = await _feeder(h, rec).tick()
        assert n == 1
        assert [job.worker_id for job in rec.jobs] == [None]
        new_row = h.pending.get(new.id)
        assert new_row.status == STATUS_SUBMITTED
        assert new_row.worker_id is None
    finally:
        await h.aclose()


# ── 2. resume releases held jobs ────────────────────────────────────


@pytest.mark.asyncio
async def test_resume_lets_feeder_submit_held_job_to_worker(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="paused")])
    try:
        held = h.hold("TV/Show/held.mkv", "w2")
        w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1

        rec = _SubmitRecorder()
        n = await _feeder(h, rec).tick()
        assert n == 1
        assert [job.worker_id for job in rec.jobs] == ["w2"]
        row = h.pending.get(held.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
    finally:
        await h.aclose()


# ── 3. disable with submitted jobs becomes draining ─────────────────


@pytest.mark.asyncio
async def test_disable_with_submitted_jobs_becomes_draining(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        for name in ("a", "b", "c"):
            h.submit(f"TV/Show/{name}.mkv", "w2")
        w = await h.control.set_state("w2", "disabled")
        assert w.state == "draining"
        assert h.registry.get("w2").state == "draining"
        assert h.control.drain_status("w2") == {"left": 3}
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


# ── 4. disable without jobs is immediate and releases held rows ─────


@pytest.mark.asyncio
async def test_disable_without_jobs_disables_and_releases_held(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        held = h.hold("TV/Show/held.mkv", "w2", handoff_count=2)
        w = await h.control.set_state("w2", "disabled")
        assert w.state == "disabled"
        assert h.registry.get("w2").state == "disabled"
        row = h.pending.get(held.id)
        assert row.status == STATUS_PENDING
        assert row.worker_id is None
        assert row.handoff_count == 2
        assert row.handed_off_from is None
    finally:
        await h.aclose()


# ── 5. drain tick cancels queued, keeps processing ──────────────────


@pytest.mark.asyncio
async def test_drain_tick_cancels_queued_and_keeps_processing(subarr_env, tmp_path):
    handler = _handler(
        queued=["/media/TV/Show/a.mkv", "/media/TV/Show/b.mkv"],
        processing=["/media/TV/Show/c.mkv"],
    )
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
        handlers={"w2": handler},
    )
    try:
        h.set_caps("w2", queue_cancel=True)
        a = h.submit("TV/Show/a.mkv", "w2", handoff_count=2)
        b = h.submit("TV/Show/b.mkv", "w2", handoff_count=2)
        c = h.submit("TV/Show/c.mkv", "w2", handoff_count=2)
        ledger_a = h.provenance.record(canonical_path="TV/Show/a.mkv", scan_id=None)
        ledger_b = h.provenance.record(canonical_path="TV/Show/b.mkv", scan_id=None)
        ledger_c = h.provenance.record(canonical_path="TV/Show/c.mkv", scan_id=None)

        changed = await h.control.drain_tick()
        assert changed is False

        cancel_reqs = [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        assert len(cancel_reqs) == 2
        assert {r.url.params["path"] for r in cancel_reqs} == {
            "/media/TV/Show/a.mkv",
            "/media/TV/Show/b.mkv",
        }

        for jid, ledger_id in ((a.id, ledger_a), (b.id, ledger_b)):
            row = h.pending.get(jid)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
            assert row.handed_off_from == "w2"
            assert row.handoff_count == 2
            assert row.submitted_generation is None
            completed, outcome = h.fetchone(
                "SELECT completed_at, outcome FROM subs_generated WHERE id = ?",
                (ledger_id,),
            )
            assert completed is not None and outcome == "handed_off"

        row_c = h.pending.get(c.id)
        assert row_c.status == STATUS_SUBMITTED
        assert row_c.worker_id == "w2"
        assert row_c.handoff_count == 2
        completed_c, outcome_c = h.fetchone(
            "SELECT completed_at, outcome FROM subs_generated WHERE id = ?",
            (ledger_c,),
        )
        assert completed_c is None and outcome_c is None
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()


# ── 6. drain tick without queue_cancel capability ───────────────────


@pytest.mark.asyncio
async def test_drain_tick_without_cancel_capability_moves_nothing(subarr_env, tmp_path):
    handler = _handler(queued=["/media/TV/Show/a.mkv"])
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
        handlers={"w2": handler},
    )
    try:
        job = h.submit("TV/Show/a.mkv", "w2")
        changed = await h.control.drain_tick()
        assert changed is False
        assert not [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        row = h.pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert row.handed_off_from is None
    finally:
        await h.aclose()


# ── 7. cancel refused or failing leaves that row; other row succeeds ─


@pytest.mark.parametrize("mode", ["false", "http500", "transport"])
@pytest.mark.asyncio
async def test_drain_tick_cancel_failure_keeps_row_and_continues(subarr_env, tmp_path, mode):
    def cancel(path):
        if path.endswith("a.mkv"):
            if mode == "false":
                return httpx.Response(200, json={"cancelled": False})
            if mode == "http500":
                return httpx.Response(500, json={"detail": "boom"})
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json={"cancelled": True})

    handler = _handler(queued=["/media/TV/Show/a.mkv", "/media/TV/Show/b.mkv"], cancel=cancel)
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
        handlers={"w2": handler},
    )
    try:
        h.set_caps("w2", queue_cancel=True)
        a = h.submit("TV/Show/a.mkv", "w2", handoff_count=1)
        b = h.submit("TV/Show/b.mkv", "w2", handoff_count=1)

        changed = await h.control.drain_tick()
        assert changed is False

        a_row = h.pending.get(a.id)
        assert a_row.status == STATUS_SUBMITTED
        assert a_row.worker_id == "w2"
        b_row = h.pending.get(b.id)
        assert b_row.status == STATUS_PENDING
        assert b_row.worker_id is None
        assert b_row.handed_off_from == "w2"
        assert b_row.handoff_count == 1

        cancel_paths = {
            r.url.params["path"]
            for r in h.request_log["w2"]
            if r.method == "POST" and r.url.path == "/queue/cancel"
        }
        assert cancel_paths == {
            "/media/TV/Show/a.mkv",
            "/media/TV/Show/b.mkv",
        }
    finally:
        await h.aclose()


# ── 8. drain completes to disabled when empty ───────────────────────


@pytest.mark.asyncio
async def test_drain_tick_completes_to_disabled_when_empty(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
    )
    try:
        job = h.submit("TV/Show/c.mkv", "w2")
        h.pending.remove(job.id)

        changed = await h.control.drain_tick()
        assert changed is True
        assert h.registry.get("w2").state == "disabled"
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


# ── 9. drain tick with unreadable queue ─────────────────────────────


@pytest.mark.asyncio
async def test_drain_tick_queue_absent_from_dict_skips_worker(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
    )
    try:
        job = h.submit("TV/Show/a.mkv", "w2")
        changed = await h.control.drain_tick(queues={"primary": {"queued": [], "processing": []}})
        assert changed is False
        assert sum(len(v) for v in h.request_log.values()) == 0
        row = h.pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert h.registry.get("w2").state == "draining"
        assert h.registry.replaces == 0
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_drain_tick_pool_queue_raising_skips_worker(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
        handlers={"w2": _handler(queue_status=500)},
    )
    try:
        job = h.submit("TV/Show/a.mkv", "w2")
        changed = await h.control.drain_tick()
        assert changed is False
        assert [r for r in h.request_log["w2"] if r.url.path == "/queue"]
        row = h.pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert h.registry.get("w2").state == "draining"
    finally:
        await h.aclose()


# ── 10. folder and unmappable jobs are skipped ──────────────────────


@pytest.mark.asyncio
async def test_drain_tick_skips_folder_and_unmappable_jobs(subarr_env, tmp_path):
    handler = _handler(queued=["/media/TV/Show"])
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining")],
        handlers={"w2": handler},
    )
    try:
        h.set_caps("w2", queue_cancel=True)
        folder = h.submit("TV/Show/", "w2", handoff_count=1)
        unmappable = h.submit("@nosuch/lib.mkv", "w2", handoff_count=1)

        changed = await h.control.drain_tick()
        assert changed is False
        assert not [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        for jid in (folder.id, unmappable.id):
            row = h.pending.get(jid)
            assert row.status == STATUS_SUBMITTED
            assert row.worker_id == "w2"
            assert row.handoff_count == 1
    finally:
        await h.aclose()


# ── 11. no draining worker -> no calls ──────────────────────────────


@pytest.mark.asyncio
async def test_drain_tick_with_no_draining_worker_makes_no_calls(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        changed = await h.control.drain_tick()
        assert changed is False
        assert sum(len(v) for v in h.request_log.values()) == 0
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()


# ── 12. stop now includes processing; refused cancel is fine ────────


@pytest.mark.asyncio
async def test_stop_now_hands_off_all_including_processing(subarr_env, tmp_path):
    def cancel(path):
        if path.endswith("c.mkv"):
            return httpx.Response(200, json={"cancelled": False, "reason": "processing"})
        return httpx.Response(200, json={"cancelled": True})

    handler = _handler(cancel=cancel)
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")], handlers={"w2": handler})
    try:
        h.set_caps("w2", queue_cancel=True)
        jobs = [h.submit(f"TV/Show/{name}.mkv", "w2", handoff_count=2) for name in ("a", "b", "c")]
        moved = await h.control.stop_now("w2")
        assert moved == 3
        for job in jobs:
            row = h.pending.get(job.id)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
            assert row.handed_off_from == "w2"
            assert row.handoff_count == 2
        assert h.registry.get("w2").state == "disabled"
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
        cancel_paths = {
            r.url.params["path"]
            for r in h.request_log["w2"]
            if r.method == "POST" and r.url.path == "/queue/cancel"
        }
        assert cancel_paths == {
            "/media/TV/Show/a.mkv",
            "/media/TV/Show/b.mkv",
            "/media/TV/Show/c.mkv",
        }
    finally:
        await h.aclose()


# ── 13. stop now when cancel raises ─────────────────────────────────


@pytest.mark.asyncio
async def test_stop_now_cancel_raising_still_moves_all(subarr_env, tmp_path):
    def cancel(_path):
        raise httpx.ConnectError("boom")

    handler = _handler(cancel=cancel)
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")], handlers={"w2": handler})
    try:
        h.set_caps("w2", queue_cancel=True)
        jobs = [h.submit(f"TV/Show/{name}.mkv", "w2", handoff_count=1) for name in ("a", "b", "c")]
        moved = await h.control.stop_now("w2")
        assert moved == 3
        for job in jobs:
            row = h.pending.get(job.id)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
            assert row.handed_off_from == "w2"
            assert row.handoff_count == 1
        assert h.registry.get("w2").state == "disabled"
    finally:
        await h.aclose()


# ── 14. last enabled worker cannot be disabled or stopped ───────────


@pytest.mark.asyncio
async def test_cannot_disable_or_stop_last_enabled_worker(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="disabled")])
    try:
        job = h.submit("TV/Show/p.mkv", "primary")
        with pytest.raises(
            subgen_workers.WorkerConfigError,
            match="cannot disable the last enabled worker",
        ):
            await h.control.set_state("primary", "disabled")
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
        assert h.registry.get("primary").state == "active"

        with pytest.raises(
            subgen_workers.WorkerConfigError,
            match="cannot disable the last enabled worker",
        ):
            await h.control.stop_now("primary")
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
        row = h.pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
    finally:
        await h.aclose()


# ── 15. primary cannot be disabled when only other worker drains ────


@pytest.mark.asyncio
async def test_cannot_disable_primary_when_only_other_worker_draining(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        with pytest.raises(subgen_workers.WorkerConfigError):
            await h.control.set_state("primary", "disabled")
        assert h.registry.replaces == 0
        assert h.registry.get("primary").state == "active"
    finally:
        await h.aclose()


# ── 16. primary can be disabled while w2 is active ──────────────────


@pytest.mark.asyncio
async def test_primary_can_be_disabled_while_another_is_active(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        w = await h.control.set_state("primary", "disabled")
        assert w.state == "disabled"
        assert h.registry.get("primary").state == "disabled"
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


# ── 17. remove with submitted / held jobs becomes draining ──────────


@pytest.mark.asyncio
async def test_remove_with_submitted_jobs_becomes_draining(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        job = h.submit("TV/Show/a.mkv", "w2")
        result = await h.control.remove("w2")
        assert result == "draining"
        w = h.registry.get("w2")
        assert w.state == "draining"
        assert w.remove_when_drained is True
        assert any(x.id == "w2" for x in h.registry.workers)
        assert h.pending.get(job.id) is not None
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_remove_with_only_held_jobs_becomes_draining(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        held = h.hold("TV/Show/held.mkv", "w2")
        result = await h.control.remove("w2")
        assert result == "draining"
        w = h.registry.get("w2")
        assert w.state == "draining"
        assert w.remove_when_drained is True
        assert any(x.id == "w2" for x in h.registry.workers)
        row = h.pending.get(held.id)
        assert row is not None
        assert row.status == STATUS_PENDING
        assert row.worker_id == "w2"
    finally:
        await h.aclose()


# ── 18. remove without jobs deletes and forgets/drops ───────────────


@pytest.mark.asyncio
async def test_remove_without_jobs_deletes_forgets_generation_and_drops_health(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        h.gens.bump("w2")
        h.gens.bump("w2")
        assert h.gens.get("w2") == 2
        assert h.health.is_eligible("w2") is True

        dropped = []
        original_drop = h.health.drop

        def recording_drop(worker_id):
            dropped.append(worker_id)
            original_drop(worker_id)

        h.health.drop = recording_drop

        result = await h.control.remove("w2")
        assert result == "removed"
        assert [w.id for w in h.registry.workers] == ["primary"]
        assert h.gens.get("w2") == 0
        assert "w2" in dropped
        assert h.health.is_eligible("w2") is False
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


# ── 19. remove primary is refused ───────────────────────────────────


@pytest.mark.asyncio
async def test_remove_primary_refused(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        with pytest.raises(
            subgen_workers.WorkerConfigError,
            match="the primary worker cannot be removed",
        ):
            await h.control.remove("primary")
        assert h.registry.replaces == 0
        assert any(w.id == "primary" for w in h.registry.workers)
    finally:
        await h.aclose()


# ── 20. remove after drain completes deletes the worker ─────────────


@pytest.mark.asyncio
async def test_remove_after_drain_completes_deletes_worker(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        h.gens.bump("w2")
        job = h.submit("TV/Show/a.mkv", "w2")
        assert await h.control.remove("w2") == "draining"
        assert h.registry.get("w2").remove_when_drained is True

        h.pending.remove(job.id)
        changed = await h.control.drain_tick()
        assert changed is True
        assert all(w.id != "w2" for w in h.registry.workers)
        assert h.gens.get("w2") == 0
        assert h.health.is_eligible("w2") is False
    finally:
        await h.aclose()


# ── 21. hand-off with no mounting worker stays pending ──────────────


@pytest.mark.asyncio
async def test_hand_off_without_mounting_worker_stays_pending(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [
            _worker("primary", path_overrides={"": None}),
            _worker("w2", state="disabled"),
        ],
    )
    try:
        held = h.hold("TV/Show/only-w2.mkv", "w2")
        assert h.pending.release_hold(held.id) is True

        rec = _SubmitRecorder()
        n = await _feeder(h, rec).tick()
        assert n == 0
        assert rec.jobs == []
        row = h.pending.get(held.id)
        assert row is not None
        assert row.status == STATUS_PENDING
        assert row.worker_id is None
        assert row.error is None
    finally:
        await h.aclose()


# ── 22. re-enable drops stale health, probes, swallows failures ─────


@pytest.mark.asyncio
async def test_re_enable_probes_after_dropping_stale_health(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="disabled")])
    try:
        assert h.health.is_eligible("w2") is True
        probe_calls = []
        eligible_during_probe = []

        async def probe_now(worker_id):
            probe_calls.append(worker_id)
            eligible_during_probe.append(h.health.is_eligible(worker_id))
            h.health.record_probe(worker_id, _caps())

        h.set_probe_now(probe_now)
        w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert probe_calls == ["w2"]
        assert eligible_during_probe == [False]
        assert h.health.is_eligible("w2") is True
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_re_enable_probe_exception_is_swallowed(subarr_env, tmp_path, caplog):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="disabled")])
    try:
        assert h.health.is_eligible("w2") is True
        calls = []

        async def probe_now(worker_id):
            calls.append(worker_id)
            raise RuntimeError("probe failed")

        h.set_probe_now(probe_now)
        with caplog.at_level(logging.WARNING):
            w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert h.registry.get("w2").state == "active"
        assert calls == ["w2"]
        assert h.health.is_eligible("w2") is False
        assert any("probe" in rec.message for rec in caplog.records)
    finally:
        await h.aclose()


# ── 23. set_state to current state is a no-op ───────────────────────


@pytest.mark.asyncio
async def test_set_state_same_state_is_noop(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        probe_calls = []

        async def probe_now(worker_id):
            probe_calls.append(worker_id)

        h.set_probe_now(probe_now)
        before = h.registry.get("w2")
        w = await h.control.set_state("w2", "active")
        assert w == before
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
        assert probe_calls == []
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_set_state_same_paused_state_is_noop(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="paused")])
    try:
        before = h.registry.get("w2")
        w = await h.control.set_state("w2", "paused")
        assert w == before
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()


# ── 24. invalid states and unknown ids ──────────────────────────────


@pytest.mark.asyncio
async def test_set_state_rejects_draining_and_unknown_states(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        for bad in ("draining", "bogus"):
            with pytest.raises(subgen_workers.WorkerConfigError):
                await h.control.set_state("w2", bad)
        with pytest.raises(KeyError):
            await h.control.set_state("nope", "paused")
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()


# ── 25. active on a draining worker clears remove_when_drained ──────


@pytest.mark.asyncio
async def test_set_active_on_draining_clears_remove_when_drained(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [
            _worker("primary"),
            _worker("w2", state="draining", remove_when_drained=True),
        ],
    )
    try:
        probe_calls = []

        async def probe_now(worker_id):
            probe_calls.append(worker_id)

        h.set_probe_now(probe_now)
        w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert w.remove_when_drained is False
        assert h.registry.get("w2").remove_when_drained is False
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
        assert probe_calls == []
    finally:
        await h.aclose()


# ── 26. feeder wiring: multi only, True aborts, exceptions continue ─


class _FakeControl:
    def __init__(self, *, result=False, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    async def drain_tick(self, queues=None):
        self.calls.append(queues)
        if self.exc is not None:
            raise self.exc
        return self.result


class _LegacySubgen:
    def __init__(self):
        self.queue_calls = 0

    async def queue(self):
        self.queue_calls += 1
        return {"queued": [], "processing": [], "queued_count": 0, "processing_count": 0}


@pytest.mark.asyncio
async def test_feeder_drain_tick_true_returns_zero(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        job = h.pending.enqueue("TV/Show/a.mkv", source="manual")
        fake = _FakeControl(result=True)
        rec = _SubmitRecorder()
        n = await _feeder(h, rec, worker_control=fake).tick()
        assert n == 0
        assert rec.jobs == []
        assert len(fake.calls) == 1
        assert set(fake.calls[0]) == {"primary", "w2"}
        assert h.pending.get(job.id).status == STATUS_PENDING
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_feeder_drain_tick_error_continues_and_submits(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        h.pending.enqueue("TV/Show/a.mkv", source="manual")
        fake = _FakeControl(exc=RuntimeError("boom"))
        rec = _SubmitRecorder()
        n = await _feeder(h, rec, worker_control=fake).tick()
        assert n == 1
        assert len(rec.jobs) == 1
        assert len(fake.calls) == 1
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_feeder_single_worker_and_legacy_never_call_drain_tick(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="disabled")],
        name="single.db",
    )
    try:
        h.pending.enqueue("TV/Show/a.mkv", source="manual")
        fake = _FakeControl(result=True)
        rec = _SubmitRecorder()
        n = await _feeder(h, rec, worker_control=fake).tick()
        assert n == 1
        assert [j.worker_id for j in rec.jobs] == [None]
        assert fake.calls == []

        legacy = _LegacySubgen()
        h.pending.enqueue("TV/Show/b.mkv", source="manual")
        fake_legacy = _FakeControl(result=True)
        rec_legacy = _SubmitRecorder()
        n2 = await _feeder(h, rec_legacy, worker_control=fake_legacy, subgen=legacy).tick()
        assert n2 == 1
        assert legacy.queue_calls == 1
        assert fake_legacy.calls == []
    finally:
        await h.aclose()


# ── 27. app wiring: WorkerControl and pool rebuild ──────────────────


@pytest.mark.usefixtures("subarr_env")
def test_app_wiring_worker_control_and_pool_rebuild(app_with_stub):
    from subarr import subgen_pool

    st = app_with_stub.app.state
    app_with_stub.portal.call(st.queue_feeder.stop)

    assert isinstance(st.worker_control, subgen_worker_control.WorkerControl)
    assert st.queue_feeder._worker_control is st.worker_control

    old = st.subgen
    assert isinstance(old, subgen_pool.SubgenPool)
    closed = []
    original_aclose = old.aclose

    async def recording_aclose():
        closed.append(True)
        await original_aclose()

    old.aclose = recording_aclose
    app_with_stub.portal.call(st.worker_control.on_pool_change)
    assert st.subgen is not old
    assert isinstance(st.subgen, subgen_pool.SubgenPool)
    assert closed == [True]
    assert [w.id for w in st.subgen.workers] == [w.id for w in st.subgen_workers.workers]


@pytest.mark.asyncio
async def test_re_enable_without_probe_now_uses_pool_probe(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="disabled")])
    try:
        assert h.health.is_eligible("w2") is True
        w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert h.health.is_eligible("w2") is True
        assert any(r.url.path == "/status" for r in h.request_log["w2"])
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_set_active_on_active_worker_clears_remove_when_drained(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", remove_when_drained=True)])
    try:
        w = await h.control.set_state("w2", "active")
        assert w.state == "active"
        assert w.remove_when_drained is False
        assert h.registry.replaces == 1
        assert h.on_pool_change_calls == 1
    finally:
        await h.aclose()


# ── review pins (#674): each kills a mutant the builder's tests missed ──


def _cancels(h, wid="w2"):
    return [
        r.url.params.get("path")
        for r in h.request_log[wid]
        if r.method == "POST" and r.url.path == "/queue/cancel"
    ]


def _on(h, job_id, wid="w2"):
    row = h.pending.get(job_id)
    return row.status == STATUS_SUBMITTED and subgen_workers.owner_worker_id(row.worker_id) == wid


def _moved(h, job_id, wid="w2"):
    row = h.pending.get(job_id)
    return row.status == STATUS_PENDING and row.worker_id is None and row.handed_off_from == wid


@pytest.mark.asyncio
async def test_pin_paused_other_worker_counts_for_the_disable_guard(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary", state="paused"), _worker("w2")])
    try:
        w = await h.control.set_state("w2", "disabled")
        assert w.state == "disabled"
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_disable_on_draining_worker_with_jobs_is_a_no_op(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        h.submit("TV/Show/a.mkv", "w2")
        w = await h.control.set_state("w2", "disabled")
        assert w is not None and w.state == "draining"
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()


def test_pin_drain_status_unknown_worker_raises(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    with pytest.raises(KeyError):
        h.control.drain_status("nope")


@pytest.mark.asyncio
async def test_pin_queue_without_processing_list_still_drains(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        h.set_caps("w2", queue_cancel=True)
        a = h.submit("TV/Show/a.mkv", "w2")
        b = h.submit("TV/Show/b.mkv", "w2")
        await h.control.drain_tick({"w2": {"queued": [{"path": "/media/TV/Show/a.mkv"}]}})
        assert _moved(h, a.id)
        assert _on(h, b.id)
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_unreadable_first_draining_worker_does_not_stop_the_next(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining"), _worker("w3", state="draining")],
        handlers={"w2": _handler(queue_status=500), "w3": _handler(queued=["/media/TV/Show/c.mkv"])},
    )
    try:
        h.set_caps("w3", queue_cancel=True)
        h.submit("TV/Show/a.mkv", "w2")
        c = h.submit("TV/Show/c.mkv", "w3")
        await h.control.drain_tick()
        assert _moved(h, c.id, "w3")
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_given_queues_dict_is_used_and_absent_worker_skipped(subarr_env, tmp_path):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining"), _worker("w3", state="draining")],
    )
    try:
        h.set_caps("w3", queue_cancel=True)
        a = h.submit("TV/Show/a.mkv", "w2")
        c = h.submit("TV/Show/c.mkv", "w3")
        changed = await h.control.drain_tick(
            {"w3": {"queued": [{"path": "/media/TV/Show/c.mkv"}], "processing": []}}
        )
        assert changed is True  # w3 drained to empty
        assert h.registry.get("w2").state == "draining"
        assert _on(h, a.id)
        assert _moved(h, c.id, "w3")
        assert not [r for r in h.request_log["w3"] if r.url.path == "/queue"]
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_drain_releases_held_rows_and_completes(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        held = h.hold("TV/Show/held.mkv", "w2")
        changed = await h.control.drain_tick({"w2": {"queued": [], "processing": []}})
        row = h.pending.get(held.id)
        assert row.status == STATUS_PENDING and row.worker_id is None
        assert changed is True
        assert h.registry.get("w2").state == "disabled"
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_skipped_jobs_do_not_stop_the_queued_one_after_them(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        h.set_caps("w2", queue_cancel=True)
        folder = h.submit("TV/Show/", "w2")
        unmappable = h.submit("@nosuch/lib.mkv", "w2")
        both = h.submit("TV/Show/both.mkv", "w2")
        proc = h.submit("TV/Show/proc.mkv", "w2")
        last = h.submit("TV/Show/last.mkv", "w2")
        queue = {
            "queued": [{"path": "/media/TV/Show/both.mkv"}, {"path": "/media/TV/Show/last.mkv"}],
            "processing": [{"path": "/media/TV/Show/both.mkv"}, {"path": "/media/TV/Show/proc.mkv"}],
        }
        await h.control.drain_tick({"w2": queue})
        assert _cancels(h) == ["/media/TV/Show/last.mkv"]
        assert _moved(h, last.id)
        for job in (folder, unmappable, both, proc):
            assert _on(h, job.id)
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_one_failed_handoff_does_not_stop_the_next_job(subarr_env, tmp_path, monkeypatch):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining")])
    try:
        h.set_caps("w2", queue_cancel=True)
        a = h.submit("TV/Show/a.mkv", "w2")
        b = h.submit("TV/Show/b.mkv", "w2")
        real = subgen_handoff.apply_handoff
        calls = []

        def flaky(db_path, job_id, from_worker, **kw):
            calls.append(job_id)
            if job_id == a.id:
                raise RuntimeError("boom")
            return real(db_path, job_id, from_worker, **kw)

        monkeypatch.setattr(subgen_handoff, "apply_handoff", flaky)
        queue = {
            "queued": [{"path": "/media/TV/Show/a.mkv"}, {"path": "/media/TV/Show/b.mkv"}],
            "processing": [],
        }
        await h.control.drain_tick({"w2": queue})
        assert calls == [a.id, b.id]
        assert _on(h, a.id)
        assert _moved(h, b.id)
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_one_failing_draining_worker_does_not_stop_the_next(subarr_env, tmp_path, monkeypatch):
    h = _Harness(
        tmp_path,
        [_worker("primary"), _worker("w2", state="draining"), _worker("w3", state="draining")],
    )
    try:
        h.set_caps("w3", queue_cancel=True)
        c = h.submit("TV/Show/c.mkv", "w3")
        real = h.pending.held_for

        def held_for(worker_id):
            if worker_id == "w2":
                raise RuntimeError("boom")
            return real(worker_id)

        monkeypatch.setattr(h.pending, "held_for", held_for)
        empty = {"queued": [], "processing": []}
        await h.control.drain_tick(
            {"w2": empty, "w3": {"queued": [{"path": "/media/TV/Show/c.mkv"}], "processing": []}}
        )
        assert _moved(h, c.id, "w3")
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_stop_now_counts_only_jobs_actually_moved(subarr_env, tmp_path, monkeypatch):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        a = h.submit("TV/Show/a.mkv", "w2")
        h.submit("TV/Show/b.mkv", "w2")
        real = subgen_handoff.apply_handoff

        def partial(db_path, job_id, from_worker, **kw):
            if job_id == a.id:
                return False
            return real(db_path, job_id, from_worker, **kw)

        monkeypatch.setattr(subgen_handoff, "apply_handoff", partial)
        assert await h.control.stop_now("w2") == 1
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_stop_now_releases_held_rows(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2")])
    try:
        held = h.hold("TV/Show/held.mkv", "w2", handoff_count=1)
        assert await h.control.stop_now("w2") == 0
        row = h.pending.get(held.id)
        assert row.status == STATUS_PENDING and row.worker_id is None and row.handoff_count == 1
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_remove_guard_applies_to_enabled_worker_only(subarr_env, tmp_path):
    h = _Harness(
        tmp_path, [_worker("primary", state="disabled"), _worker("w2"), _worker("w3", state="disabled")]
    )
    try:
        with pytest.raises(subgen_workers.WorkerConfigError):
            await h.control.remove("w2")
        assert h.registry.replaces == 0
        assert await h.control.remove("w3") == "removed"
        assert [w.id for w in h.registry.workers] == ["primary", "w2"]
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_pin_remove_on_draining_worker_already_marked_saves_nothing(subarr_env, tmp_path):
    h = _Harness(tmp_path, [_worker("primary"), _worker("w2", state="draining", remove_when_drained=True)])
    try:
        h.submit("TV/Show/a.mkv", "w2")
        assert await h.control.remove("w2") == "draining"
        assert h.registry.replaces == 0
        assert h.on_pool_change_calls == 0
    finally:
        await h.aclose()
