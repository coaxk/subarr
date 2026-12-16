"""#674 / #679: one enabled worker that is not the primary must use the
worker-aware code paths.

Edge cases covered (each test pins one rule of the task brief):
1.  legacy_single is True only for no enabled worker or a sole primary;
2.  is_multi_pool follows legacy_single, and a broken fake is False;
3.  w2 sole: a w2-owned entry still processing on w2 stays open (probe B);
4.  w2 sole: a w2 entry gone from w2's queue with a sidecar closes written;
5.  w2 sole: a bumped w2 generation never arbitrates; no sidecar closes
    no_output, a young entry stays open;
6.  w2 sole: a disabled primary's entry closes only on a sidecar;
7.  w2 sole: an unreadable w2 queue skips its entries (primary empty);
8.  primary sole: queue() is called with no arguments, queue_all never;
9.  w2 sole feeder: a w2 row still listed by w2 survives (probe B part 2);
10. w2 sole feeder: old w2 rows absent from w2's queue are swept, young kept;
11. w2 sole feeder: NULL-owner rows are swept with the legacy grace;
12. a pool of only w_c sweeps a NULL-owner row;
13. w2 sole feeder: a listed w2 row is kept, a NULL row swept, INFO says 1;
14. primary sole feeder: one legacy sweep call with no worker/skip keyword;
15. w2 sole restart: per-worker only, no coordinator, pending untouched;
16. w2 sole restart: a failing w2 queue orphans w2's results, never raises;
17. primary sole restart: queue() with no argument, no only_worker;
18. w2 sole webhook: a sidecar completes the row written;
19. w2 sole webhook: no sidecar leaves the row open, matched 0;
20. primary sole webhook: completes without a sidecar as today;
21. w2 sole queue page: worker-aware shape; primary sole: today's shape.
"""

from __future__ import annotations

import logging
import types

import pytest
from pool_helpers import make_pool
from test_completion_watcher_workers import _age as cw_age
from test_completion_watcher_workers import _handler as cw_handler
from test_completion_watcher_workers import _ledger as cw_ledger
from test_completion_watcher_workers import _plant as cw_plant
from test_completion_watcher_workers import _row as cw_row
from test_completion_watcher_workers import _state as cw_state
from test_completion_watcher_workers import _watcher as cw_watcher
from test_completion_watcher_workers import _worker as cw_worker
from test_orphan_sweep_workers import _db_store_gens as os_db_store_gens
from test_orphan_sweep_workers import _feeder as os_feeder
from test_orphan_sweep_workers import _make_scan as os_make_scan
from test_orphan_sweep_workers import _restart_env as os_restart_env
from test_orphan_sweep_workers import _submit as os_submit
from test_orphan_sweep_workers import _SubmitRecorder as os_SubmitRecorder


def _fail_state():
    return {"fail": True}


def _w2_sole_pool(*, primary_state=None, w2_state=None, w2_overrides=None):
    specs = {
        "primary": (
            cw_worker("primary", state="disabled"),
            cw_handler(primary_state if primary_state is not None else _fail_state()),
        ),
        "w2": (
            cw_worker(
                "w2",
                state="active",
                path_overrides={"": "/d"} if w2_overrides is None else w2_overrides,
            ),
            cw_handler(w2_state if w2_state is not None else cw_state()),
        ),
    }
    return make_pool(specs)


def _primary_sole_pool(*, primary_state=None, w2_state=None):
    specs = {
        "primary": (
            cw_worker("primary"),
            cw_handler(primary_state if primary_state is not None else cw_state()),
        ),
        "w2": (
            cw_worker("w2", state="disabled"),
            cw_handler(w2_state if w2_state is not None else cw_state()),
        ),
    }
    return make_pool(specs)


def _six_pools():
    def w(wid, state="active"):
        return cw_worker(wid, state=state)

    return [
        make_pool({"primary": (w("primary"), cw_handler(cw_state()))}),
        make_pool(
            {
                "primary": (w("primary"), cw_handler(cw_state())),
                "w2": (w("w2", "disabled"), cw_handler(cw_state())),
            }
        ),
        make_pool(
            {
                "primary": (w("primary", "disabled"), cw_handler(cw_state())),
                "w2": (w("w2"), cw_handler(cw_state())),
            }
        ),
        make_pool(
            {
                "primary": (w("primary"), cw_handler(cw_state())),
                "w2": (w("w2"), cw_handler(cw_state())),
            }
        ),
        make_pool(
            {
                "primary": (w("primary", "disabled"), cw_handler(cw_state())),
                "w2": (w("w2", "disabled"), cw_handler(cw_state())),
            }
        ),
        make_pool({"w2": (w("w2"), cw_handler(cw_state()))}),
    ]


# ── 1-2: predicate ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_1_legacy_single_shapes(subarr_env):
    pools = _six_pools()
    try:
        got = [pool.legacy_single() for pool, _req in pools]
    finally:
        for pool, _req in pools:
            await pool.aclose()
    assert got == [True, True, False, False, True, False]


@pytest.mark.asyncio
async def test_2_is_multi_pool_shapes_and_broken_fakes(subarr_env):
    from subarr import subgen_pool

    pools = _six_pools()
    try:
        got = [subgen_pool.is_multi_pool(pool) for pool, _req in pools]
    finally:
        for pool, _req in pools:
            await pool.aclose()
    assert got == [False, False, True, True, False, True]

    class MultiFalseNoLegacy:
        def multi(self):
            return False

        def queue_all(self):
            return []

    class LegacyRaises:
        def multi(self):
            return False

        def queue_all(self):
            return []

        def legacy_single(self):
            raise RuntimeError("boom")

    assert subgen_pool.is_multi_pool(MultiFalseNoLegacy()) is False
    assert subgen_pool.is_multi_pool(LegacyRaises()) is False


# ── 3-8: completion watcher ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_3_probe_b_w2_processing_stays_open(subarr_env, tmp_path):
    prov, db = cw_ledger(tmp_path)
    rel = "TV/W/busy.mkv"
    cw_plant(rel, srt=False)
    lid = prov.record(canonical_path=rel, scan_id="s", worker_id="w2", submitted_generation=0)
    cw_age(db, lid, 200)
    pool, _requests = _w2_sole_pool(
        primary_state=cw_state(),
        w2_state=cw_state(processing=["/d/TV/W/busy.mkv"]),
    )
    w = cw_watcher(prov, pool)
    await w._pass_pending()
    assert cw_row(db, lid) == (None, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_4_w2_gone_with_sidecar_closes_written(subarr_env, tmp_path):
    prov, db = cw_ledger(tmp_path)
    rel = "TV/W/written.mkv"
    cw_plant(rel, srt=True)
    lid = prov.record(canonical_path=rel, scan_id="s", worker_id="w2")
    cw_age(db, lid, 200)
    pool, _requests = _w2_sole_pool()
    w = cw_watcher(prov, pool)
    await w._pass_pending()
    assert cw_row(db, lid)[0] is not None
    assert cw_row(db, lid)[1] == "written"
    await pool.aclose()


@pytest.mark.asyncio
async def test_5_w2_sole_never_arbitrated(subarr_env, tmp_path):
    from subarr.subgen_generations import GenerationStore

    prov, db = cw_ledger(tmp_path)
    old = "TV/W/no_out.mkv"
    young = "TV/W/young.mkv"
    cw_plant(old, srt=False)
    cw_plant(young, srt=False)
    lid_old = prov.record(canonical_path=old, scan_id="s", worker_id="w2", submitted_generation=0)
    lid_young = prov.record(canonical_path=young, scan_id="s", worker_id="w2", submitted_generation=0)
    cw_age(db, lid_old, 200)
    cw_age(db, lid_young, 119)
    gens = GenerationStore(db)
    gens.bump("w2")
    try:
        pool, _requests = _w2_sole_pool()
        w = cw_watcher(prov, pool, generations=gens)
        await w._pass_pending()
        assert cw_row(db, lid_old)[0] is not None
        assert cw_row(db, lid_old)[1] == "no_output"
        assert cw_row(db, lid_young) == (None, None)
        await pool.aclose()
    finally:
        gens.close()


@pytest.mark.asyncio
async def test_6_disabled_primary_entry_only_closes_on_sidecar(subarr_env, tmp_path):
    prov, db = cw_ledger(tmp_path)
    no_srt = "TV/W/primary_no.mkv"
    with_srt = "TV/W/primary_yes.mkv"
    cw_plant(no_srt, srt=False)
    cw_plant(with_srt, srt=True)
    l_no = prov.record(canonical_path=no_srt, scan_id="s", worker_id=None)
    l_yes = prov.record(canonical_path=with_srt, scan_id="s", worker_id=None)
    cw_age(db, l_no, 200)
    cw_age(db, l_yes, 200)
    pool, _requests = _w2_sole_pool()
    w = cw_watcher(prov, pool)
    await w._pass_pending()
    assert cw_row(db, l_no) == (None, None)
    assert cw_row(db, l_yes)[0] is not None
    assert cw_row(db, l_yes)[1] == "written"
    await pool.aclose()


@pytest.mark.asyncio
async def test_7_w2_queue_500_primary_empty_leaves_entry_open(subarr_env, tmp_path):
    prov, db = cw_ledger(tmp_path)
    rel = "TV/W/unreadable.mkv"
    cw_plant(rel, srt=False)
    lid = prov.record(canonical_path=rel, scan_id="s", worker_id="w2")
    cw_age(db, lid, 200)
    pool, _requests = _w2_sole_pool(
        primary_state=cw_state(),
        w2_state={"fail": True},
    )
    w = cw_watcher(prov, pool)
    await w._pass_pending()
    assert cw_row(db, lid) == (None, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_8_primary_sole_uses_legacy_queue_call(subarr_env, tmp_path):
    prov, db = cw_ledger(tmp_path)
    rel = "TV/W/control.mkv"
    cw_plant(rel, srt=True)
    lid = prov.record(canonical_path=rel, scan_id="s")
    pool, requests = _primary_sole_pool()
    calls = []
    orig_queue = pool.queue

    async def spy_queue(*args, **kwargs):
        calls.append((args, kwargs))
        return await orig_queue(*args, **kwargs)

    async def no_queue_all(*args, **kwargs):
        raise AssertionError("queue_all must not be called")

    pool.queue = spy_queue
    pool.queue_all = no_queue_all
    w = cw_watcher(prov, pool)
    await w._pass_pending()
    assert calls == [((), {})]
    assert cw_row(db, lid)[1] == "written"
    assert any(r.url.path == "/queue" for r in requests["primary"])
    await pool.aclose()


# ── 9-14: pending feeder sweep ──────────────────────────────────────


@pytest.mark.asyncio
async def test_9_probe_b_part2_w2_row_still_listed_survives(subarr_env, tmp_path):
    _db, store, _gens = os_db_store_gens(tmp_path, "t9.db")
    job = os_submit(store, "TV/a.mkv", worker="w2", age=120)
    pool, _requests = _w2_sole_pool(
        primary_state=cw_state(),
        w2_state=cw_state(processing=["/d/TV/a.mkv"]),
    )
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    assert await feeder.tick() == 0
    assert store.get(job.id) is not None
    await pool.aclose()


@pytest.mark.asyncio
async def test_10_w2_rows_absent_from_w2_queue_swept_young_kept(subarr_env, tmp_path):
    _db, store, _gens = os_db_store_gens(tmp_path, "t10.db")
    old = os_submit(store, "TV/gone.mkv", worker="w2", age=120)
    young = os_submit(store, "TV/young.mkv", worker="w2", age=59)
    pool, _requests = _w2_sole_pool()
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    assert await feeder.tick() == 0
    assert store.get(old.id) is None
    assert store.get(young.id) is not None
    await pool.aclose()


@pytest.mark.asyncio
async def test_11_null_owner_rows_swept_with_legacy_grace(subarr_env, tmp_path):
    _db, store, _gens = os_db_store_gens(tmp_path, "t11.db")
    old = os_submit(store, "TV/p_old.mkv", worker=None, age=120)
    young = os_submit(store, "TV/p_young.mkv", worker=None, age=59)
    pool, _requests = _w2_sole_pool()
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    assert await feeder.tick() == 0
    assert store.get(old.id) is None
    assert store.get(young.id) is not None
    await pool.aclose()


@pytest.mark.asyncio
async def test_12_pool_of_only_w_c_sweeps_null_owner_row(subarr_env, tmp_path):
    _db, store, _gens = os_db_store_gens(tmp_path, "t12.db")
    job = os_submit(store, "TV/lost.mkv", worker=None, age=120)
    pool, _requests = make_pool({"w_c": (cw_worker("w_c"), cw_handler(cw_state()))})
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    assert await feeder.tick() == 0
    assert store.get(job.id) is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_13_listed_w2_row_kept_null_row_swept_info_one(subarr_env, tmp_path, caplog):
    _db, store, _gens = os_db_store_gens(tmp_path, "t13.db")
    listed = os_submit(store, "TV/listed.mkv", worker="w2", age=120)
    other = os_submit(store, "TV/other.mkv", worker=None, age=120)
    pool, _requests = _w2_sole_pool(
        w2_state=cw_state(queued=["/d/TV/listed.mkv"]),
    )
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    with caplog.at_level(logging.INFO):
        assert await feeder.tick() == 0
    assert store.get(listed.id) is not None
    assert store.get(other.id) is None
    info = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO
        and "resolved 1 orphaned SUBMITTED job(s) subgen no longer has" in r.message
    ]
    assert len(info) == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_14_primary_sole_one_legacy_sweep_call(subarr_env, tmp_path):
    _db, store, _gens = os_db_store_gens(tmp_path, "t14.db")
    os_submit(store, "TV/old.mkv", worker=None, age=120)
    pool, _requests = _primary_sole_pool()
    calls = []
    orig = store.resolve_orphaned_submitted

    def spy(live_subgen_paths, *, older_than_s, **kwargs):
        calls.append((live_subgen_paths, older_than_s, kwargs))
        return orig(live_subgen_paths, older_than_s=older_than_s, **kwargs)

    store.resolve_orphaned_submitted = spy
    feeder = os_feeder(store, pool, os_SubmitRecorder(), target=0)
    assert await feeder.tick() == 0
    assert len(calls) == 1
    assert "worker" not in calls[0][2]
    assert "skip" not in calls[0][2]
    assert calls[0][2] == {}
    await pool.aclose()


# ── 15-17: restart reconcile ────────────────────────────────────────


@pytest.mark.asyncio
async def test_15_w2_sole_restart_per_worker_no_coordinator(subarr_env, tmp_path):
    from subarr import scan_store, worker_restart

    _db, pending, scans, prov = os_restart_env(tmp_path, "t15.db")
    detected = 1_000_000.0
    scan = os_make_scan(
        scans,
        detected - 100,
        [
            ("TV/x.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/y.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/p.mkv", scan_store.PATH_STATUS_OK, None),
        ],
    )
    job = pending.enqueue("TV/x.mkv", source="gaps")
    pending.mark_submitted(job.id, worker_id="w2", generation=0)
    before = pending.get(job.id).to_dict()

    class SpyCoordinator:
        def __init__(self):
            self.calls = 0

        async def resolve_loss(self, job):
            self.calls += 1
            raise AssertionError("coordinator must not be called")

        async def worker_gone(self, worker_id):
            self.calls += 1
            raise AssertionError("coordinator must not be called")

    coord = SpyCoordinator()
    pool, requests = _w2_sole_pool(
        w2_state=cw_state(processing=["/d/TV/y.mkv"]),
    )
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
        "TV/x.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/y.mkv": scan_store.PATH_STATUS_OK,
        "TV/p.mkv": scan_store.PATH_STATUS_OK,
    }
    assert coord.calls == 0
    assert pending.get(job.id).to_dict() == before
    assert any(r.url.path == "/queue" for r in requests["w2"])
    assert not [r for r in requests["primary"] if r.url.path == "/queue"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_16_w2_sole_restart_queue_failure_orphans_w2_only(subarr_env, tmp_path):
    from subarr import scan_store, worker_restart

    _db, pending, scans, prov = os_restart_env(tmp_path, "t16.db")
    detected = 1_000_000.0
    scan = os_make_scan(
        scans,
        detected - 100,
        [
            ("TV/x.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/y.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/p.mkv", scan_store.PATH_STATUS_OK, None),
        ],
    )
    pool, _requests = _w2_sole_pool(w2_state={"fail": True})
    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=detected,
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=None,
    )
    assert n == 2
    got = {r.path: r.status for r in scans.get(scan.id).results}
    assert got == {
        "TV/x.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/y.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/p.mkv": scan_store.PATH_STATUS_OK,
    }
    await pool.aclose()


@pytest.mark.asyncio
async def test_17_primary_sole_restart_legacy_queue_and_no_only_worker(subarr_env):
    from subarr import worker_restart

    pool, _requests = _primary_sole_pool()
    queue_calls = []
    orig_queue = pool.queue

    async def spy_queue(*args, **kwargs):
        queue_calls.append((args, kwargs))
        return await orig_queue(*args, **kwargs)

    pool.queue = spy_queue

    class SpyScans:
        def __init__(self):
            self.calls = []

        def mark_orphaned_before(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return 0

    class SpyProvenance:
        def completed_paths_since(self, since):
            return set()

    scans = SpyScans()
    n = await worker_restart.reconcile_worker_restart(
        worker_id="primary",
        detected_at=12345.0,
        subgen=pool,
        scans=scans,
        provenance=SpyProvenance(),
        pending=types.SimpleNamespace(),
        coordinator=types.SimpleNamespace(),
    )
    assert n == 0
    assert queue_calls == [((), {})]
    assert len(scans.calls) == 1
    args, kwargs = scans.calls[0]
    assert args == (12345.0,)
    assert "only_worker" not in kwargs
    await pool.aclose()


# ── 18-20: webhook ──────────────────────────────────────────────────


def _install_pool(app_with_stub, pool):
    app_with_stub.app.state.subgen = pool


def _close(app_with_stub, pool):
    app_with_stub.portal.call(pool.aclose)


def test_18_webhook_w2_sole_with_sidecar_completes_written(app_with_stub):
    app = app_with_stub.app
    pool, _requests = _w2_sole_pool()
    _install_pool(app_with_stub, pool)
    canonical = "TV/W18/a.mkv"
    cw_plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/d/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] == 1
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is not None
    assert rows[0].outcome == "written"
    _close(app_with_stub, pool)


def test_19_webhook_w2_sole_without_sidecar_leaves_row_open(app_with_stub):
    app = app_with_stub.app
    pool, _requests = _w2_sole_pool()
    _install_pool(app_with_stub, pool)
    canonical = "TV/W19/a.mkv"
    cw_plant(canonical, srt=False)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/d/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] == 0
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is None
    assert rows[0].outcome is None
    _close(app_with_stub, pool)


def test_20_webhook_primary_sole_completes_without_sidecar(app_with_stub):
    app = app_with_stub.app
    pool, _requests = _primary_sole_pool()
    _install_pool(app_with_stub, pool)
    canonical = "TV/W20/a.mkv"
    cw_plant(canonical, srt=False)
    app.state.provenance.record(canonical_path=canonical, scan_id="s")
    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] == 1
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is not None
    assert rows[0].outcome is None
    _close(app_with_stub, pool)


# ── 21: queue page ──────────────────────────────────────────────────


def _quiesce(client) -> None:
    state = client.app.state
    for name in ("watcher", "queue_feeder", "subgen_watchdog"):
        task = getattr(state, name, None)
        if task is not None and hasattr(task, "stop"):
            client.portal.call(task.stop)


def test_21_queue_page_w2_sole_worker_aware_and_primary_sole_legacy(app_with_stub):
    c = app_with_stub
    _quiesce(c)

    w2_body = {
        "processing": [{"path": "/d/TV/a.mkv", "type": "transcribe"}],
        "queued": [],
        "processing_count": 1,
        "queued_count": 0,
        "idle": False,
        "version": "w2-ver",
    }
    w2_pool, _requests = make_pool(
        {
            "primary": (cw_worker("primary", state="disabled"), cw_handler(_fail_state())),
            "w2": (
                cw_worker("w2", path_overrides={"": "/d"}),
                cw_handler({"queue": w2_body, "fail": False}),
            ),
        }
    )
    c.app.state.subgen = w2_pool
    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {
        "processing",
        "queued",
        "processing_count",
        "queued_count",
        "history",
        "history_counts",
        "history_window_s",
        "arena_active",
    }
    assert "idle" not in body
    assert "version" not in body
    assert body["processing_count"] == 1
    assert [t["path"] for t in body["processing"]] == ["/d/TV/a.mkv"]
    assert body["processing"][0]["worker_id"] == "w2"
    assert "worker_name" in body["processing"][0]
    c.portal.call(w2_pool.aclose)

    primary_body = {
        "processing": [{"path": "/media/TV/p.mkv", "type": "transcribe"}],
        "queued": [],
        "processing_count": 1,
        "queued_count": 0,
        "idle": False,
        "version": "test",
    }
    primary_pool, _requests2 = make_pool(
        {
            "primary": (
                cw_worker("primary"),
                cw_handler({"queue": primary_body, "fail": False}),
            ),
            "w2": (
                cw_worker("w2", state="disabled", path_overrides={"": "/d"}),
                cw_handler(cw_state()),
            ),
        }
    )
    c.app.state.subgen = primary_pool
    r2 = c.get("/api/queue")
    assert r2.status_code == 200
    body2 = r2.json()
    assert set(body2) == {
        "processing",
        "queued",
        "processing_count",
        "queued_count",
        "idle",
        "version",
        "history",
        "history_counts",
        "history_window_s",
        "arena_active",
    }
    assert body2["processing_count"] == 1
    assert body2["processing"][0]["path"] == "/media/TV/p.mkv"
    assert "worker_id" not in body2["processing"][0]
    assert "worker_name" not in body2["processing"][0]
    c.portal.call(primary_pool.aclose)


def test_2b_is_multi_pool_ignores_truthy_non_bool_answers(subarr_env):
    from unittest.mock import MagicMock

    from subarr import subgen_pool

    # A MagicMock answers every method with a truthy mock: only real booleans count.
    assert subgen_pool.is_multi_pool(MagicMock()) is False

    fake = MagicMock()
    fake.multi.return_value = False
    fake.legacy_single.return_value = False
    assert subgen_pool.is_multi_pool(fake) is True
    fake.legacy_single.return_value = 0
    assert subgen_pool.is_multi_pool(fake) is False
    fake.multi.return_value = True
    assert subgen_pool.is_multi_pool(fake) is True
