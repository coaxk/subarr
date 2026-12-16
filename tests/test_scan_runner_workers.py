"""Worker-aware scan runner and feeder submit (#674, #679).

Every test pins one change from the worker-carrying scan path:
- the runner resolves the scan's worker, translates paths with that worker's
  mapping and sends /batch with the storage worker id only when it is not None;
- a primary worker's overrides apply in a multi-worker install, while a legacy
  subgen object without `worker` keeps today's one-argument path;
- the per-request task gate reads the dispatch worker's caps, never the
  combined snapshot, and with one worker it keeps reading caps_provider();
- a not-mounted library or a worker removed mid-scan is a path error with no
  request and no outcome_recorder call;
- scan results and ledger rows carry the storage worker id (None = primary),
  and mark_orphaned_before can filter by owner worker;
- the feeder submit threads the job's worker into scan, runner, caps, ledger
  and the worker's generation.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import time

import httpx
import pytest
from pool_helpers import make_pool, ok_handler


def _batch_handler(version: str = "Subgen 2026.12.4, stable-ts 0.7"):
    """ok_handler plus a /batch that classifies as PATH_STATUS_OK."""
    base = ok_handler(version=version)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/batch":
            return httpx.Response(
                200,
                json={
                    "walked": 1,
                    "queued": 1,
                    "skipped": 0,
                    "already_in_queue": 0,
                    "no_audio": 0,
                    "pending_language_detect": 0,
                },
            )
        return base(req)

    return handler


def _batch_requests(recorded: list[httpx.Request]) -> list[httpx.Request]:
    return [r for r in recorded if r.method == "POST" and r.url.path == "/batch"]


def _reachable_caps(**kw):
    from subarr.subgen_client import SubgenCapabilities

    base = dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version="v",
    )
    return dataclasses.replace(base, **kw)


def _store(tmp_path, name: str = "scans.db"):
    from subarr import scan_store
    from subarr.migrate import run_migrations

    db = tmp_path / name
    run_migrations(db)
    return scan_store.ScanStore(db), db


async def _await_scan(runner, scan, **kw) -> None:
    runner.start(scan, **kw)
    task = runner._tasks[scan.id]
    await task
    # Let the done callback (which pops the per-scan state) run.
    await asyncio.sleep(0)


# ── 1 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_sends_batch_to_the_scans_worker_with_its_mapping(subarr_env, tmp_path):
    from subarr import scan_store
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000", path_overrides={"": "/d"})
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False, worker_id="w2")

    await _await_scan(runner, scan, worker_id="w2")

    w2_batches = _batch_requests(requests["w2"])
    assert len(w2_batches) == 1
    assert w2_batches[0].url.params["directory"] == "/d/TV/a.mkv"
    assert _batch_requests(requests["primary"]) == []
    done = store.get(scan.id)
    assert done.status == scan_store.SCAN_STATUS_DONE
    assert done.results[0].status == scan_store.PATH_STATUS_OK
    await pool.aclose()


# ── 2 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_primary_in_multi_uses_primary_overrides(subarr_env, tmp_path):
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000", path_overrides={"": "/p"})
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False)

    await _await_scan(runner, scan)  # worker_id None = primary

    primary_batches = _batch_requests(requests["primary"])
    assert len(primary_batches) == 1
    assert primary_batches[0].url.params["directory"] == "/p/TV/a.mkv"
    assert _batch_requests(requests["w2"]) == []
    await pool.aclose()


# ── 3 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_default_worker_sends_no_worker_kwarg(subarr_env, tmp_path):
    from subarr import paths, scan_store
    from subarr.scan_runner import ScanRunner

    class LegacySubgen:
        """Plain fake with today's batch signature (no worker attribute/kwarg)."""

        def __init__(self):
            self.calls = []

        async def batch(
            self, directory, *, reverse, audio_language_override, task, ignore_forced, bypass_skip
        ):
            self.calls.append(directory)
            return 200, {"walked": 1, "queued": 1, "skipped": 0, "already_in_queue": 0}

    sg = LegacySubgen()
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: sg)
    scan = store.create(["TV/a.mkv"], reverse=False)

    await _await_scan(runner, scan)

    expected = paths.canonical_to_subgen_batch("TV/a.mkv")
    assert sg.calls == [expected]
    done = store.get(scan.id)
    assert done.status == scan_store.SCAN_STATUS_DONE
    assert done.results[0].status == scan_store.PATH_STATUS_OK


# ── 4 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_worker_pool_request_identical(subarr_env, tmp_path):
    from subarr import paths
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_client import SubgenClient
    from subarr.subgen_workers import Worker

    handler = _batch_handler()
    primary = Worker("primary", "subgen", "http://p:9000")
    pool, requests = make_pool({"primary": (primary, handler)})
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False)

    await _await_scan(runner, scan)

    pool_batch = _batch_requests(requests["primary"])
    assert len(pool_batch) == 1

    direct_requests: list[httpx.Request] = []

    def recording_handler(req: httpx.Request) -> httpx.Response:
        direct_requests.append(req)
        return handler(req)

    client = SubgenClient(base_url="http://p:9000")
    client._client = httpx.AsyncClient(
        base_url="http://p:9000", transport=httpx.MockTransport(recording_handler)
    )
    await client.batch(
        paths.canonical_to_subgen_batch("TV/a.mkv"),
        reverse=False,
        audio_language_override=None,
        task=None,
        ignore_forced=False,
        bypass_skip=False,
    )
    await client.aclose()
    direct_batch = _batch_requests(direct_requests)
    assert len(direct_batch) == 1

    a, b = pool_batch[0], direct_batch[0]
    assert a.url.path == b.url.path == "/batch"
    assert sorted(a.url.params.multi_items()) == sorted(b.url.params.multi_items())
    await pool.aclose()


# ── 5 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_task_uses_dispatch_workers_caps_not_combined(subarr_env, tmp_path):
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import Worker

    health = WorkerHealthBook()
    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, requests = make_pool(
        {"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())},
        health=health,
    )
    health.record_probe("primary", _reachable_caps(per_request_task=True))
    health.record_probe("w2", _reachable_caps(per_request_task=False))
    combined = _reachable_caps(per_request_task=False)
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool, caps_provider=lambda: combined)
    path_tasks = {"TV/a.mkv": "translate"}

    scan_primary = store.create(["TV/a.mkv"], reverse=False)
    await _await_scan(runner, scan_primary, path_tasks=path_tasks)
    primary_batches = _batch_requests(requests["primary"])
    assert len(primary_batches) == 1
    assert primary_batches[0].url.params.get("task") == "translate"

    scan_w2 = store.create(["TV/a.mkv"], reverse=False, worker_id="w2")
    await _await_scan(runner, scan_w2, path_tasks=path_tasks, worker_id="w2")
    w2_batches = _batch_requests(requests["w2"])
    assert len(w2_batches) == 1
    assert "task" not in w2_batches[0].url.params
    await pool.aclose()


# ── 6 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_single_worker_task_gate_reads_caps_provider(subarr_env, tmp_path):
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import Worker

    # Health says per_request_task True, caps_provider says False -> provider
    # wins with one worker, so no task param is sent.
    health_a = WorkerHealthBook()
    primary_a = Worker("primary", "subgen", "http://p:9000")
    pool_a, requests_a = make_pool({"primary": (primary_a, _batch_handler())}, health=health_a)
    health_a.record_probe("primary", _reachable_caps(per_request_task=True))
    store_a, _db = _store(tmp_path, "a.db")
    runner_a = ScanRunner(
        store=store_a,
        subgen_provider=lambda: pool_a,
        caps_provider=lambda: _reachable_caps(per_request_task=False),
    )
    scan_a = store_a.create(["TV/a.mkv"], reverse=False)
    await _await_scan(runner_a, scan_a, path_tasks={"TV/a.mkv": "translate"})
    batches_a = _batch_requests(requests_a["primary"])
    assert len(batches_a) == 1
    assert "task" not in batches_a[0].url.params
    await pool_a.aclose()

    # Health says False, caps_provider says True -> the provider's task goes out.
    health_b = WorkerHealthBook()
    primary_b = Worker("primary", "subgen", "http://p:9000")
    pool_b, requests_b = make_pool({"primary": (primary_b, _batch_handler())}, health=health_b)
    health_b.record_probe("primary", _reachable_caps(per_request_task=False))
    store_b, _db = _store(tmp_path, "b.db")
    runner_b = ScanRunner(
        store=store_b,
        subgen_provider=lambda: pool_b,
        caps_provider=lambda: _reachable_caps(per_request_task=True),
    )
    scan_b = store_b.create(["TV/a.mkv"], reverse=False)
    await _await_scan(runner_b, scan_b, path_tasks={"TV/a.mkv": "translate"})
    batches_b = _batch_requests(requests_b["primary"])
    assert len(batches_b) == 1
    assert batches_b[0].url.params.get("task") == "translate"
    await pool_b.aclose()


# ── 7 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_not_mounted_worker_marks_path_error_without_request(two_libraries, tmp_path):
    from subarr import scan_store
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000", path_overrides={"": None})
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    errors: list[str] = []
    outcomes: list[tuple[str, str]] = []
    store, _db = _store(tmp_path)
    runner = ScanRunner(
        store=store,
        subgen_provider=lambda: pool,
        error_recorder=errors.append,
        outcome_recorder=lambda path, status, detail: outcomes.append((path, status)),
    )

    scan = store.create(["TV/a.mkv"], reverse=False, worker_id="w2")
    await _await_scan(runner, scan, worker_id="w2")
    done = store.get(scan.id)
    result = done.results[0]
    assert result.status == scan_store.PATH_STATUS_ERROR
    assert "not mounted" in (result.error or "")
    assert _batch_requests(requests["w2"]) == []
    assert _batch_requests(requests["primary"]) == []
    assert errors == ["WorkerNotMountedError"]
    assert outcomes == []
    assert done.status == scan_store.SCAN_STATUS_DONE

    # A second path in the same scan on a library w2 DOES mount still runs.
    scan2 = store.create(["TV/a.mkv", "@disk2/Movies/film.mkv"], reverse=False, worker_id="w2")
    await _await_scan(runner, scan2, worker_id="w2")
    done2 = store.get(scan2.id)
    assert done2.status == scan_store.SCAN_STATUS_DONE
    assert done2.results[0].status == scan_store.PATH_STATUS_ERROR
    assert "not mounted" in (done2.results[0].error or "")
    assert done2.results[1].status == scan_store.PATH_STATUS_OK
    dirs = [r.url.params["directory"] for r in _batch_requests(requests["w2"])]
    assert dirs == ["/media2/Movies/film.mkv"]
    assert [path for path, _ in outcomes] == ["@disk2/Movies/film.mkv"]
    await pool.aclose()


# ── 8 ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_worker_marks_path_error_without_request(subarr_env, tmp_path):
    from subarr import scan_store
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False, worker_id="gone")

    await _await_scan(runner, scan, worker_id="gone")

    done = store.get(scan.id)
    assert done.status == scan_store.SCAN_STATUS_DONE
    result = done.results[0]
    assert result.status == scan_store.PATH_STATUS_ERROR
    assert "no longer configured" in (result.error or "")
    assert "gone" in (result.error or "")
    assert requests["primary"] == []
    assert requests["w2"] == []
    await pool.aclose()


# ── 9 ───────────────────────────────────────────────────────────────────────


def test_result_worker_id_persisted_for_non_primary_only(tmp_path):
    store, db = _store(tmp_path)

    scan = store.create(["TV/a.mkv", "TV/b.mkv"], False, worker_id="w2")
    assert [r.worker_id for r in scan.results] == ["w2", "w2"]
    assert all("worker_id" in r.to_dict() for r in scan.results)
    assert [r.worker_id for r in store.get(scan.id).results] == ["w2", "w2"]

    default = store.create(["TV/a.mkv"], False)
    assert all("worker_id" not in r.to_dict() for r in default.results)

    conn = sqlite3.connect(str(db))
    try:
        w2_json = conn.execute("SELECT results_json FROM scans WHERE id = ?", (scan.id,)).fetchone()[0]
        default_json = conn.execute("SELECT results_json FROM scans WHERE id = ?", (default.id,)).fetchone()[
            0
        ]
    finally:
        conn.close()
    assert '"worker_id"' in w2_json
    assert "worker_id" not in default_json


# ── 10 ──────────────────────────────────────────────────────────────────────


def _orphan_setup(tmp_path, name: str):
    from subarr import scan_store

    store, _db = _store(tmp_path, f"{name}.db")
    scan = store.create(["TV/a.mkv", "TV/b.mkv"], False)
    scan.results[0].worker_id = None
    scan.results[1].worker_id = "w2"
    for result in scan.results:
        result.status = scan_store.PATH_STATUS_OK
    store.save(scan)
    return store, scan


def test_mark_orphaned_before_only_worker_filters_by_result_worker(tmp_path):
    from subarr import scan_store

    cutoff = time.time() + 10

    store, scan = _orphan_setup(tmp_path, "only_w2")
    n = store.mark_orphaned_before(cutoff, completed_paths=set(), live_basenames=set(), only_worker="w2")
    assert n == 1
    got = {r.path: r for r in store.get(scan.id).results}
    assert got["TV/a.mkv"].status == scan_store.PATH_STATUS_OK  # worker None = primary
    assert got["TV/b.mkv"].status == scan_store.PATH_STATUS_ORPHANED

    store2, scan2 = _orphan_setup(tmp_path, "only_primary")
    n = store2.mark_orphaned_before(
        cutoff, completed_paths=set(), live_basenames=set(), only_worker="primary"
    )
    assert n == 1
    got = {r.path: r for r in store2.get(scan2.id).results}
    assert got["TV/a.mkv"].status == scan_store.PATH_STATUS_ORPHANED
    assert got["TV/b.mkv"].status == scan_store.PATH_STATUS_OK

    store3, scan3 = _orphan_setup(tmp_path, "all_workers")
    n = store3.mark_orphaned_before(cutoff, completed_paths=set(), live_basenames=set())
    assert n == 2
    got = {r.path: r for r in store3.get(scan3.id).results}
    assert all(r.status == scan_store.PATH_STATUS_ORPHANED for r in got.values())


# ── 11 ──────────────────────────────────────────────────────────────────────


def test_check_can_scan_worker_specific(subarr_env):
    from subarr.scan_runner import CompatModeError, ScanRunner
    from subarr.subgen_client import SubgenCapabilities
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    health = WorkerHealthBook()
    pool, _requests = make_pool(
        {"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())},
        health=health,
    )
    runner = ScanRunner(
        store=None,
        subgen_provider=lambda: pool,
        caps_provider=lambda: SubgenCapabilities.unreachable(),
    )

    # w2's last probe failed -> worker-specific reachability message.
    health.record_probe("w2", SubgenCapabilities.unreachable("down"))
    with pytest.raises(CompatModeError) as exc:
        runner._check_can_scan(worker_id="w2")
    assert "w2" in str(exc.value)
    assert "not reachable" in str(exc.value)

    # w2 reachable but lacks /batch -> today's /batch compat message.
    health.record_probe("w2", _reachable_caps(has_batch=False))
    with pytest.raises(CompatModeError) as exc:
        runner._check_can_scan(worker_id="w2")
    assert "Scan submission requires the /batch endpoint" in str(exc.value)

    # w2 never probed (caps None) -> proceed.
    fresh_health = WorkerHealthBook()
    fresh_pool, _ = make_pool(
        {"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())},
        health=fresh_health,
        eligible=False,
    )
    fresh_runner = ScanRunner(store=None, subgen_provider=lambda: fresh_pool)
    fresh_runner._check_can_scan(worker_id="w2")

    # No worker arg still reads caps_provider only: pool health is ok but the
    # provider says unreachable -> today's message.
    ok_health = WorkerHealthBook()
    ok_pool, _ = make_pool(
        {"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())},
        health=ok_health,
    )
    ok_runner = ScanRunner(
        store=None,
        subgen_provider=lambda: ok_pool,
        caps_provider=lambda: SubgenCapabilities.unreachable(),
    )
    with pytest.raises(CompatModeError) as exc:
        ok_runner._check_can_scan()
    assert "subgen is not reachable" in str(exc.value)


# ── 12 ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_cleans_worker_state_after_scan(subarr_env, tmp_path):
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, _requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False, worker_id="w2")

    runner.start(scan, worker_id="w2")
    assert scan.id in runner._worker_ids
    task = runner._tasks[scan.id]
    await task
    await asyncio.sleep(0)

    assert scan.id not in runner._worker_ids
    await pool.aclose()


# ── 13-15: the real feeder submit closure ───────────────────────────────────


def _wait_scan_terminal(state, scan_id: str, timeout: float = 5.0):
    end = time.time() + timeout
    while time.time() < end:
        scan = state.scans.get(scan_id)
        if scan is not None and scan.status in ("done", "error"):
            return scan
        time.sleep(0.02)
    raise AssertionError(f"scan {scan_id} did not finish")


def test_feeder_submit_threads_worker_into_scan_and_ledger(app_with_stub):
    from subarr.subgen_workers import Worker

    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)
    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000", path_overrides={"": "/d"})
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    st.subgen = pool
    assert st.subgen_generations.bump("w2") == 1
    assert st.subgen_generations.bump("w2") == 2

    job = st.pending_queue.enqueue("TV/a.mkv", source="gaps")
    job = dataclasses.replace(job, worker_id="w2")
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    scan = st.scans.list_recent()[0]
    done = _wait_scan_terminal(st, scan.id)
    assert [r.worker_id for r in done.results] == ["w2"]
    assert all("worker_id" in r.to_dict() for r in done.results)

    rows = st.provenance.query_by_path("TV/a.mkv")
    assert len(rows) == 1
    assert rows[0].worker_id == "w2"
    assert rows[0].submitted_generation == 2

    # The request went through w2's mapping (pool was swapped in live).
    dirs = [r.url.params["directory"] for r in _batch_requests(requests["w2"])]
    assert dirs == ["/d/TV/a.mkv"]


def test_feeder_submit_primary_job_stores_null_worker(app_with_stub):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)
    generations = st.subgen_generations
    primary_gen = generations.get("primary")

    job = st.pending_queue.enqueue("TV/Show/ep.mkv", source="gaps")
    assert job.worker_id is None
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    scan = st.scans.list_recent()[0]
    done = _wait_scan_terminal(st, scan.id)
    assert all(r.worker_id is None for r in done.results)
    assert all("worker_id" not in r.to_dict() for r in done.results)

    rows = st.provenance.query_by_path("TV/Show/ep.mkv")
    assert len(rows) == 1
    assert rows[0].worker_id is None
    assert rows[0].submitted_generation == primary_gen
    assert isinstance(rows[0].submitted_generation, int)


def test_feeder_submit_literal_primary_is_null(app_with_stub):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)

    job = st.pending_queue.enqueue("TV/Show/ep.mkv", source="gaps")
    job = dataclasses.replace(job, worker_id="primary")
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    scan = st.scans.list_recent()[0]
    done = _wait_scan_terminal(st, scan.id)
    assert all(r.worker_id is None for r in done.results)
    assert all("worker_id" not in r.to_dict() for r in done.results)

    rows = st.provenance.query_by_path("TV/Show/ep.mkv")
    assert len(rows) == 1
    assert rows[0].worker_id is None


# ── 16 ──────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_scheduler_started_scan_defaults_to_primary(subarr_env, tmp_path):
    from subarr import paths
    from subarr.scan_runner import ScanRunner
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    calls: list[tuple[str, dict]] = []
    orig_batch = pool.batch

    async def recording_batch(directory, **kw):
        calls.append((directory, kw))
        return await orig_batch(directory, **kw)

    pool.batch = recording_batch
    store, _db = _store(tmp_path)
    runner = ScanRunner(store=store, subgen_provider=lambda: pool)
    scan = store.create(["TV/a.mkv"], reverse=False)

    await _await_scan(runner, scan)  # no worker_id, like the scheduler's start(scan)

    assert len(calls) == 1
    directory, kw = calls[0]
    assert directory == paths.canonical_to_subgen_batch("TV/a.mkv")
    assert "worker_id" not in kw
    assert len(_batch_requests(requests["primary"])) == 1
    assert _batch_requests(requests["w2"]) == []
    await pool.aclose()


# ── submit-time caps source (#674) ──────────────────────────────────────────


def _record_submit_caps(monkeypatch) -> list[tuple[str, object]]:
    """Wrap resolve_for_job and plan_job_dispatch so each records the caps
    object _feeder_submit hands it, then runs the real function."""
    import subarr.submission_language as sl

    seen: list[tuple[str, object]] = []
    real_resolve, real_plan = sl.resolve_for_job, sl.plan_job_dispatch

    def resolve(job, **kw):
        seen.append(("resolve", kw.get("caps")))
        return real_resolve(job, **kw)

    def plan(job, decision, **kw):
        seen.append(("plan", kw.get("caps")))
        return real_plan(job, decision, **kw)

    monkeypatch.setattr(sl, "resolve_for_job", resolve)
    monkeypatch.setattr(sl, "plan_job_dispatch", plan)
    return seen


def _two_worker_pool_with_distinct_caps(st):
    from subarr.subgen_workers import Worker

    primary = Worker("primary", "subgen", "http://p:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, _requests = make_pool({"primary": (primary, _batch_handler()), "w2": (w2, _batch_handler())})
    primary_caps = _reachable_caps(version="2026.12.4-primary")
    w2_caps = _reachable_caps(version="2026.12.4-w2")
    pool.health.seed_caps("primary", primary_caps)
    pool.health.seed_caps("w2", w2_caps)
    st.subgen = pool
    st.subgen_caps = _reachable_caps(version="2026.12.4-combined")
    return primary_caps, w2_caps


def test_feeder_submit_multi_worker_job_uses_that_workers_caps(app_with_stub, monkeypatch):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)
    _primary_caps, w2_caps = _two_worker_pool_with_distinct_caps(st)
    seen = _record_submit_caps(monkeypatch)

    job = dataclasses.replace(st.pending_queue.enqueue("TV/a.mkv", source="gaps"), worker_id="w2")
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    assert [name for name, _ in seen] == ["resolve", "plan"]
    assert all(caps is w2_caps for _, caps in seen)


def test_feeder_submit_multi_worker_primary_job_uses_primary_caps_not_combined(app_with_stub, monkeypatch):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)
    primary_caps, _w2_caps = _two_worker_pool_with_distinct_caps(st)
    seen = _record_submit_caps(monkeypatch)

    job = st.pending_queue.enqueue("TV/a.mkv", source="gaps")
    assert job.worker_id is None
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    assert [name for name, _ in seen] == ["resolve", "plan"]
    assert all(caps is primary_caps for _, caps in seen)


def test_feeder_submit_single_worker_reads_subgen_caps_not_health_book(app_with_stub, monkeypatch):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)
    # The health book keeps the last REACHABLE caps; subgen_caps is today's
    # source and must win with one worker (byte-identity).
    st.subgen.health.seed_caps("primary", _reachable_caps(version="2026.12.4-health"))
    today = _reachable_caps(version="2026.12.4-today")
    st.subgen_caps = today
    seen = _record_submit_caps(monkeypatch)

    job = st.pending_queue.enqueue("TV/a.mkv", source="gaps")
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    assert [name for name, _ in seen] == ["resolve", "plan"]
    assert all(caps is today for _, caps in seen)


def test_feeder_submit_legacy_client_reads_subgen_caps_even_with_worker(app_with_stub, monkeypatch):
    st = app_with_stub.app.state
    # Stop the app's own feeder loop so it cannot race this direct submit.
    app_with_stub.portal.call(st.queue_feeder.stop)

    class _Legacy:  # no `worker`: not pool-aware (D11)
        async def batch(self, directory, **kw):
            return 200, {"status": "queued"}

        async def queue(self):
            return {"queue": []}

        async def aclose(self):
            return None

    st.subgen = _Legacy()
    today = _reachable_caps(version="2026.12.4-today")
    st.subgen_caps = today
    seen = _record_submit_caps(monkeypatch)

    job = dataclasses.replace(st.pending_queue.enqueue("TV/a.mkv", source="gaps"), worker_id="w2")
    app_with_stub.portal.call(st.queue_feeder._submit_job, job)

    assert all(caps is today for _, caps in seen)
