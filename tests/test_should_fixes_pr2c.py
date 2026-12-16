"""#674 / #679: edge cases for the PR 2c review rework fixes.

Fix A: restart reconcile with an unreadable queue defers submitted jobs.
Fix B: draining an unreachable worker releases held jobs and can complete.
Fix C: stop now drops a job whose subtitle is already on disk.
Fix D: the primary URL can never equal an extra worker's URL.
Fix E: the feeder reads the pending table in keyset pages.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import httpx
import pytest
from pool_helpers import make_pool, ok_handler
from test_orphan_sweep_workers import (
    _coordinator,
    _db_store_gens,
    _make_scan,
    _pool,
    _restart_env,
    _state,
)
from test_subgen_worker_control import _feeder as _control_feeder
from test_subgen_worker_control import _handler as _control_handler
from test_subgen_worker_control import _Harness as _ControlHarness
from test_subgen_worker_control import _SubmitRecorder as _ControlSubmitRecorder
from test_subgen_worker_control import _worker as _control_worker

from subarr import (
    config,
    config_store,
    pending_queue,
    scan_store,
    subgen_handoff,
    subgen_workers,
    worker_restart,
)

STATUS_PENDING = pending_queue.STATUS_PENDING
STATUS_SUBMITTED = pending_queue.STATUS_SUBMITTED


# ── local helpers ───────────────────────────────────────────────────


class _SpyCoord:
    def __init__(self):
        self.calls = []

    async def resolve_loss(self, job):
        self.calls.append(job.id)
        return subgen_handoff.LOST


def _worker_obj(wid, *, state="active", level=1, name=None):
    return subgen_workers.Worker(wid, name or wid, f"http://{wid}:9000", state=state, level=level)


def _queue_json(queued=(), processing=(), *, fail=False):
    return {
        "queued": [{"path": p} for p in queued],
        "processing": [{"path": p} for p in processing],
        "queued_count": len(queued),
        "processing_count": len(processing),
    }


def _json_handler(body=None, *, fail=False):
    base = ok_handler()

    def handler(req):
        if req.method == "GET" and req.url.path == "/queue":
            if fail:
                return httpx.Response(500, json={"detail": "queue read failed"})
            return httpx.Response(200, json=body if body is not None else _queue_json())
        return base(req)

    return handler


def _pool_with(w2_handler):
    specs = {
        "primary": (_worker_obj("primary", level=1), _json_handler()),
        "w2": (_worker_obj("w2", level=2), w2_handler),
    }
    pool, _requests = make_pool(specs)
    return pool


def _primary_only_failing_pool():
    pool, _requests = make_pool({"primary": (_worker_obj("primary", level=1), _json_handler(fail=True))})
    return pool


def _set_row(store, job_id, **cols):
    assignments = ", ".join(f"{key} = ?" for key in cols)
    store._conn.execute(
        f"UPDATE pending_queue SET {assignments} WHERE id = ?",
        (*cols.values(), job_id),
    )


# ── Fix A: restart reconcile with an unreadable queue defers ────────


@pytest.mark.asyncio
async def test_a1_multi_queue_failure_defers_submitted_jobs(subarr_env, tmp_path, caplog):
    _db, pending, scans, prov = _restart_env(tmp_path, "a1.db")
    pool = _pool(w2_state=_state(fail=True))
    spy = _SpyCoord()
    detected = time.time()
    scan = _make_scan(
        scans,
        detected - 100,
        [
            ("TV/a.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/b.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/orphan.mkv", scan_store.PATH_STATUS_OK, "w2"),
        ],
    )
    a = pending.enqueue("TV/a.mkv", source="gaps")
    b = pending.enqueue("TV/b.mkv", source="gaps")
    for job in (a, b):
        pending.mark_submitted(job.id, worker_id="w2", generation=0)

    with caplog.at_level(logging.WARNING, logger="subarr.worker_restart"):
        n = await worker_restart.reconcile_worker_restart(
            worker_id="w2",
            detected_at=detected,
            subgen=pool,
            scans=scans,
            provenance=prov,
            pending=pending,
            coordinator=spy,
        )

    assert n == 1
    assert spy.calls == []
    for job in (a, b):
        row = pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
        assert row.handoff_count == 0
        assert row.handed_off_from is None
    got = {r.path: r.status for r in scans.get(scan.id).results}
    assert got["TV/orphan.mkv"] == scan_store.PATH_STATUS_ORPHANED
    assert got["TV/a.mkv"] == scan_store.PATH_STATUS_OK
    assert got["TV/b.mkv"] == scan_store.PATH_STATUS_OK
    assert any(
        "queue unreadable, 2 submitted job(s)" in rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
    )
    await pool.aclose()


@pytest.mark.asyncio
async def test_a2_multi_non_dict_queue_body_is_unreadable(subarr_env, tmp_path, caplog):
    _db, pending, scans, prov = _restart_env(tmp_path, "a2.db")
    pool = _pool_with(_json_handler([{"path": "/media/TV/a.mkv"}]))
    spy = _SpyCoord()
    detected = time.time()
    scan = _make_scan(
        scans,
        detected - 100,
        [
            ("TV/a.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/orphan.mkv", scan_store.PATH_STATUS_OK, "w2"),
        ],
    )
    a = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(a.id, worker_id="w2", generation=0)

    with caplog.at_level(logging.WARNING, logger="subarr.worker_restart"):
        n = await worker_restart.reconcile_worker_restart(
            worker_id="w2",
            detected_at=detected,
            subgen=pool,
            scans=scans,
            provenance=prov,
            pending=pending,
            coordinator=spy,
        )

    assert n == 1
    assert spy.calls == []
    row = pending.get(a.id)
    assert row.status == STATUS_SUBMITTED
    assert row.worker_id == "w2"
    assert row.handoff_count == 0
    assert row.handed_off_from is None
    got = {r.path: r.status for r in scans.get(scan.id).results}
    assert got["TV/orphan.mkv"] == scan_store.PATH_STATUS_ORPHANED
    assert got["TV/a.mkv"] == scan_store.PATH_STATUS_OK
    assert any(
        "queue unreadable, 1 submitted job(s)" in rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
    )
    await pool.aclose()


@pytest.mark.asyncio
async def test_a3_multi_readable_empty_queue_hands_off_as_today(subarr_env, tmp_path, caplog):
    db, pending, scans, prov = _restart_env(tmp_path, "a3.db")
    pool = _pool(w2_state=_state())
    coord = _coordinator(db, pending, pool)
    detected = time.time()
    a = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(a.id, worker_id="w2", generation=0)

    with caplog.at_level(logging.WARNING, logger="subarr.worker_restart"):
        await worker_restart.reconcile_worker_restart(
            worker_id="w2",
            detected_at=detected,
            subgen=pool,
            scans=scans,
            provenance=prov,
            pending=pending,
            coordinator=coord,
        )

    row = pending.get(a.id)
    assert row.status == STATUS_PENDING
    assert row.handed_off_from == "w2"
    assert row.handoff_count == 1
    assert not any("queue unreadable" in rec.getMessage() for rec in caplog.records)
    await pool.aclose()


@pytest.mark.asyncio
async def test_a4_non_multi_failing_queue_keeps_legacy_body(subarr_env, tmp_path):
    _db, pending, scans, prov = _restart_env(tmp_path, "a4.db")
    pool = _primary_only_failing_pool()
    detected = time.time()
    scan = _make_scan(
        scans,
        detected - 100,
        [
            ("TV/a.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/b.mkv", scan_store.PATH_STATUS_OK, "w2"),
            ("TV/c.mkv", scan_store.PATH_STATUS_OK, None),
        ],
    )
    a = pending.enqueue("TV/a.mkv", source="gaps")
    pending.mark_submitted(a.id, worker_id="w2", generation=0)

    n = await worker_restart.reconcile_worker_restart(
        worker_id="w2",
        detected_at=detected,
        subgen=pool,
        scans=scans,
        provenance=prov,
        pending=pending,
        coordinator=_SpyCoord(),
    )

    assert n == 3
    got = {r.path: r.status for r in scans.get(scan.id).results}
    assert got == {
        "TV/a.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/b.mkv": scan_store.PATH_STATUS_ORPHANED,
        "TV/c.mkv": scan_store.PATH_STATUS_ORPHANED,
    }
    assert pending.get(a.id).status == STATUS_SUBMITTED
    await pool.aclose()


# ── Fix B: draining an unreachable worker ───────────────────────────


@pytest.mark.asyncio
async def test_b5_unreachable_draining_worker_releases_holds_and_is_removed(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining", remove_when_drained=True)],
        name="b5.db",
    )
    try:
        held = [h.hold("TV/Show/h1.mkv", "w2"), h.hold("TV/Show/h2.mkv", "w2")]
        changed = await h.control.drain_tick(queues={"primary": _queue_json()})
        assert changed is True
        assert [w.id for w in h.registry.workers] == ["primary"]
        for job in held:
            row = h.pending.get(job.id)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b6_unreachable_draining_worker_releases_holds_and_is_disabled(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining")],
        name="b6.db",
    )
    try:
        held = [h.hold("TV/Show/h1.mkv", "w2"), h.hold("TV/Show/h2.mkv", "w2")]
        changed = await h.control.drain_tick(queues={"primary": _queue_json()})
        assert changed is True
        assert h.registry.get("w2").state == "disabled"
        for job in held:
            row = h.pending.get(job.id)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b7_unreachable_keeps_submitted_and_stays_draining(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining")],
        name="b7.db",
    )
    try:
        submitted = h.submit("TV/Show/sub.mkv", "w2")
        held = h.hold("TV/Show/held.mkv", "w2")
        changed = await h.control.drain_tick(queues={"primary": _queue_json()})
        assert changed is False
        assert h.registry.get("w2").state == "draining"
        sub_row = h.pending.get(submitted.id)
        assert sub_row.status == STATUS_SUBMITTED
        assert sub_row.worker_id == "w2"
        held_row = h.pending.get(held.id)
        assert held_row.status == STATUS_PENDING
        assert held_row.worker_id is None
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b8_unreachable_nothing_held_changes_nothing(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining")],
        name="b8.db",
    )
    try:
        submitted = h.submit("TV/Show/sub.mkv", "w2")
        replaces_before = h.registry.replaces
        changed = await h.control.drain_tick(queues={"primary": _queue_json()})
        assert changed is False
        assert h.registry.get("w2").state == "draining"
        assert h.registry.replaces == replaces_before
        row = h.pending.get(submitted.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b9_queues_none_and_queue_raising_releases_holds_and_completes(subarr_env, tmp_path, caplog):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining", remove_when_drained=True)],
        handlers={"w2": _control_handler(queue_status=500)},
        name="b9.db",
    )
    try:
        held = [h.hold("TV/Show/h1.mkv", "w2"), h.hold("TV/Show/h2.mkv", "w2")]
        with caplog.at_level(logging.INFO, logger="subarr.subgen_worker_control"):
            changed = await h.control.drain_tick()
        assert changed is True
        assert [w.id for w in h.registry.workers] == ["primary"]
        for job in held:
            row = h.pending.get(job.id)
            assert row.status == STATUS_PENDING
            assert row.worker_id is None
        messages = [rec.getMessage() for rec in caplog.records]
        assert any("queue read failed for worker w2" in m for m in messages)
        assert any("drain: worker w2 unreachable, released 2 held job(s)" in m for m in messages)
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b10_readable_draining_worker_cancel_path_unchanged(subarr_env, tmp_path):
    handler = _control_handler(queued=["/media/TV/Show/a.mkv"], processing=["/media/TV/Show/c.mkv"])
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining")],
        handlers={"w2": handler},
        name="b10.db",
    )
    try:
        h.set_caps("w2", queue_cancel=True)
        job = h.submit("TV/Show/a.mkv", "w2")
        processing = h.submit("TV/Show/c.mkv", "w2")
        changed = await h.control.drain_tick()
        assert changed is False
        cancels = [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        assert [r.url.params["path"] for r in cancels] == ["/media/TV/Show/a.mkv"]
        row = h.pending.get(job.id)
        assert row.status == STATUS_PENDING
        assert row.handed_off_from == "w2"
        still = h.pending.get(processing.id)
        assert still.status == STATUS_SUBMITTED
        assert still.worker_id in ("w2", subgen_workers.storage_worker_id("w2"))
    finally:
        await h.aclose()


# ── Fix C: stop now and a subtitle already on disk ──────────────────


@pytest.mark.asyncio
async def test_c11_stop_now_drops_finished_job_and_hands_off_the_other(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2")],
        name="c11.db",
    )
    try:
        h.set_caps("w2", queue_cancel=True)
        finished = h.submit("TV/Show/ep.mkv", "w2")
        no_sidecar = h.submit("TV/a.mkv", "w2")
        ledger = h.provenance.record(canonical_path="TV/Show/ep.mkv", scan_id=None)

        moved = await h.control.stop_now("w2")

        assert moved == 1
        assert h.pending.get(finished.id) is None
        other = h.pending.get(no_sidecar.id)
        assert other.status == STATUS_PENDING
        assert other.handed_off_from == "w2"
        cancels = [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        assert all(r.url.params["path"] != "/media/TV/Show/ep.mkv" for r in cancels)
        completed, _outcome = h.fetchone(
            "SELECT completed_at, outcome FROM subs_generated WHERE id = ?",
            (ledger,),
        )
        assert completed is None
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_c12_stale_sidecar_still_hands_off_the_job(subarr_env, tmp_path, media_root):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2")],
        name="c12.db",
    )
    try:
        job = h.submit("TV/Show/ep.mkv", "w2")
        submitted_at = 2_000_000_000
        h._exec(
            "UPDATE pending_queue SET submitted_at = ? WHERE id = ?",
            (submitted_at, job.id),
        )
        srt = Path(media_root) / "TV" / "Show" / "ep.en.srt"
        stale = submitted_at - 400
        os.utime(srt, (stale, stale))

        moved = await h.control.stop_now("w2")

        assert moved == 1
        row = h.pending.get(job.id)
        assert row.status == STATUS_PENDING
        assert row.handed_off_from == "w2"
    finally:
        await h.aclose()


# ── Fix D: the primary URL can never equal an extra worker's URL ────


def test_d13_primary_url_clash(subarr_env):
    disabled = subgen_workers.Worker(id="w3", name="W3", url="http://sg:9000", state="disabled")
    active = subgen_workers.Worker(id="w2", name="W2", url="http://sg:9000")
    primary = subgen_workers.Worker(id="primary", name="subgen", url="http://sg:9000")
    bad = subgen_workers.Worker(id="wb", name="Bad", url="http://[bad")

    assert subgen_workers.primary_url_clash("HTTP://SG:9000/", [active]) is active
    assert subgen_workers.primary_url_clash("http://sg:9000", [disabled]) is disabled
    assert subgen_workers.primary_url_clash("http://sg:9000", [primary]) is None
    assert subgen_workers.primary_url_clash("http://other:9000", [active]) is None
    assert subgen_workers.primary_url_clash("http://[bad", [active]) is None
    assert subgen_workers.primary_url_clash("http://sg:9000", [bad]) is None


def test_d14_load_workers_returns_saved_primary_url_worker_unchanged(subarr_env):
    primary_url = config.settings.subgen_url
    config_store.save_override(
        "subgen_workers",
        [
            {"id": "primary", "name": "subgen", "state": "active"},
            {"id": "w2", "name": "W2", "url": primary_url, "state": "paused"},
        ],
    )

    workers, read_ok = subgen_workers.load_workers()

    assert read_ok is True
    assert [(w.id, w.url, w.state) for w in workers] == [
        ("primary", primary_url, "active"),
        ("w2", primary_url, "paused"),
    ]


def _install_extra_worker(client, *, name="Extra", url="http://sg2.test:9000"):
    registry = client.app.state.subgen_workers
    primary = next(w for w in registry.workers if w.is_primary)
    extra = subgen_workers.Worker(id="w2", name=name, url=url)
    registry.replace((primary, extra))
    return extra


def test_d15_save_credentials_subgen_url_clash_returns_422(app_with_stub, monkeypatch):
    monkeypatch.delenv("SUBGEN_URL", raising=False)
    _install_extra_worker(app_with_stub, name="Extra", url="http://sg2.test:9000")
    before_overrides = dict(config_store.load_overrides())
    before_url = config.settings.subgen_url

    r = app_with_stub.put(
        "/api/integrations/subgen/credentials",
        json={"url": "HTTP://SG2.TEST:9000/"},
    )

    assert r.status_code == 422
    assert "this URL is already used by worker 'Extra'" in r.json()["detail"]
    assert config_store.load_overrides() == before_overrides
    assert config.settings.subgen_url == before_url


def test_d15_save_credentials_subgen_url_different_returns_200(app_with_stub, monkeypatch):
    monkeypatch.delenv("SUBGEN_URL", raising=False)
    _install_extra_worker(app_with_stub, name="Extra", url="http://sg2.test:9000")
    from subarr.routers import onboarding as onboarding_router

    async def _no_rebuild(_state, reprobe=True):
        return None

    monkeypatch.setattr(onboarding_router, "_rebuild_runtime_clients", _no_rebuild)

    r = app_with_stub.put(
        "/api/integrations/subgen/credentials",
        json={"url": "http://new-subgen.test:9000"},
    )

    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "subgen_url" in body["applied"]
    assert config.settings.subgen_url == "http://new-subgen.test:9000"
    assert config_store.load_overrides()["subgen_url"] == "http://new-subgen.test:9000"


def test_d15_save_credentials_subgen_url_env_set_managed_by_env(app_with_stub):
    _install_extra_worker(app_with_stub, name="Extra", url="http://sg2.test:9000")
    before_overrides = dict(config_store.load_overrides())

    r = app_with_stub.put(
        "/api/integrations/subgen/credentials",
        json={"url": "HTTP://SG2.TEST:9000/"},
    )

    assert r.status_code == 200
    body = r.json()
    assert "subgen_url" in body["managed_by_env"]
    assert body["applied"] == []
    assert config_store.load_overrides() == before_overrides


def test_d15b_onboarding_clash_not_applied_and_other_field_still_applies(subarr_env, monkeypatch, caplog):
    monkeypatch.delenv("SUBGEN_URL", raising=False)
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)
    config_store.save_override(
        "subgen_workers",
        [{"id": "w2", "name": "Extra", "url": "http://sg2.test:9000", "state": "active"}],
    )
    before_url = config.settings.subgen_url

    with caplog.at_level(logging.WARNING, logger="subarr.routers.onboarding"):
        from subarr.routers.onboarding import _apply_progress_to_settings

        _apply_progress_to_settings(
            {
                "subgen_url": "HTTP://SG2.TEST:9000/",
                "ollama_model": "wizard-model",
            }
        )

    assert config.settings.subgen_url == before_url
    assert config.settings.ollama_model == "wizard-model"
    overrides = config_store.load_overrides()
    assert "subgen_url" not in overrides
    assert overrides["ollama_model"] == "wizard-model"
    assert any(
        "already used by worker" in rec.getMessage() and "Extra" in rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
    )


def test_d15b_onboarding_different_url_applied_as_today(subarr_env, monkeypatch):
    monkeypatch.delenv("SUBGEN_URL", raising=False)
    config_store.save_override(
        "subgen_workers",
        [{"id": "w2", "name": "Extra", "url": "http://sg2.test:9000", "state": "active"}],
    )

    from subarr.routers.onboarding import _apply_progress_to_settings

    _apply_progress_to_settings({"subgen_url": "http://other-subgen.test:9000"})

    assert config.settings.subgen_url == "http://other-subgen.test:9000"
    assert config_store.load_overrides()["subgen_url"] == "http://other-subgen.test:9000"


def test_d15c_registry_startup_clash_logs_error_without_changing_or_saving(subarr_env, caplog):
    primary_url = config.settings.subgen_url
    config_store.save_override(
        "subgen_workers",
        [
            {"id": "primary", "name": "subgen", "state": "active"},
            {"id": "w2", "name": "W2", "url": primary_url, "state": "paused"},
        ],
    )
    before_overrides = dict(config_store.load_overrides())

    with caplog.at_level(logging.ERROR, logger="subarr.subgen_workers"):
        registry = subgen_workers.WorkerRegistry()

    assert [(w.id, w.url, w.state) for w in registry.workers] == [
        ("primary", primary_url, "active"),
        ("w2", primary_url, "paused"),
    ]
    assert config_store.load_overrides() == before_overrides
    assert any(
        rec.levelno == logging.ERROR
        and "SUBGEN_URL" in rec.getMessage()
        and "w2" in rec.getMessage()
        and "W2" in rec.getMessage()
        for rec in caplog.records
    )


def test_d16_router_normalise_url_is_the_same_object(subarr_env):
    from subarr.routers import subgen_workers as router_sw

    assert router_sw.normalise_url is subgen_workers.normalise_url


# ── Fix E: keyset pagination and reconcile candidates ───────────────


def test_e17_pending_page_keyset_matches_full_sorted_list(subarr_env, tmp_path):
    _db, store, _gens = _db_store_gens(tmp_path, "e17.db")
    for i in range(200):
        job = store.enqueue(f"TV/e{i:03d}.mkv", source="gaps")
        store._conn.execute(
            "UPDATE pending_queue SET priority = ?, position = ?, created_at = ? WHERE id = ?",
            (i % 3, float(i % 5), 1_700_000_000.0 + (i % 4), job.id),
        )

    expected = [
        j.id
        for j in sorted(
            store.list(status=STATUS_PENDING),
            key=lambda j: (-j.priority, j.position, j.created_at, j.id),
        )
    ]

    got = []
    after = None
    for _guard in range(200):  # 200 rows / 7 per page: a non-advancing key must fail, not hang
        page = store.pending_page(after, 7)
        if not page:
            break
        assert len(page) <= 7
        got.extend(j.id for j in page)
        after = store.page_key(page[-1])

    assert got == expected
    assert len(got) == 200
    assert len(set(got)) == 200
    assert store.pending_page(after, 7) == []


@pytest.mark.asyncio
async def test_e18_page_boundary_fetches(subarr_env, tmp_path, monkeypatch):
    for count, expected_calls in ((64, 2), (63, 1)):
        h = _ControlHarness(
            tmp_path,
            [_control_worker("primary"), _control_worker("w2", state="paused")],
            name=f"e18_{count}.db",
        )
        try:
            for i in range(count):
                h.hold(f"TV/Show/h{i:03d}.mkv", "w2")
            calls = []
            orig = h.pending.pending_page

            def spy(after, limit, _orig=orig, _calls=calls):
                _calls.append((after, limit))
                return _orig(after, limit)

            monkeypatch.setattr(h.pending, "pending_page", spy)
            rec = _ControlSubmitRecorder()
            n = await _control_feeder(h, rec, target=2).tick()
            assert n == 0
            assert len(calls) == expected_calls
        finally:
            await h.aclose()


@pytest.mark.asyncio
async def test_e19_single_room_tick_reads_one_page_and_never_lists_pending(subarr_env, tmp_path, monkeypatch):
    h = _ControlHarness(tmp_path, [_control_worker("primary")], name="e19.db")
    try:
        for i in range(300):
            h.pending.enqueue(f"TV/r{i:03d}.mkv", source="backfill")
        first_path = h.pending.list(status=STATUS_PENDING)[0].canonical_path
        page_calls = []
        list_calls = []
        orig_page = h.pending.pending_page
        orig_list = h.pending.list

        def spy_page(after, limit):
            page_calls.append((after, limit))
            return orig_page(after, limit)

        def spy_list(status=None):
            list_calls.append(status)
            return orig_list(status=status)

        monkeypatch.setattr(h.pending, "pending_page", spy_page)
        monkeypatch.setattr(h.pending, "list", spy_list)
        rec = _ControlSubmitRecorder()

        n = await _control_feeder(h, rec, target=1).tick()

        assert n == 1
        assert len(page_calls) == 1
        assert STATUS_PENDING not in list_calls
        assert [job.canonical_path for job in rec.jobs] == [first_path]
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_e20_second_page_fetched_after_ineligible_first_page(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="paused")],
        name="e20.db",
    )
    try:
        for i in range(64):
            h.hold(f"TV/Show/h{i:03d}.mkv", "w2")
        eligible = h.pending.enqueue("TV/eligible.mkv", source="backfill")
        page_calls = []
        orig = h.pending.pending_page

        def spy(after, limit):
            page_calls.append((after, limit))
            return orig(after, limit)

        h.pending.pending_page = spy
        rec = _ControlSubmitRecorder()

        n = await _control_feeder(h, rec, target=2).tick()

        assert n == 1
        assert len(page_calls) == 2
        assert [job.canonical_path for job in rec.jobs] == ["TV/eligible.mkv"]
        assert h.pending.get(eligible.id).status == STATUS_SUBMITTED
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_e21_adopted_row_does_not_shift_later_rows(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary")],
        handlers={"primary": _control_handler(queued=["/media/TV/row000.mkv"])},
        name="e21.db",
    )
    try:
        paths = [f"TV/row{i:03d}.mkv" for i in range(70)]
        for path in paths:
            h.pending.enqueue(path, source="backfill")
        rec = _ControlSubmitRecorder()

        n = await _control_feeder(h, rec, target=100).tick()

        assert n == 70
        assert [job.canonical_path for job in rec.jobs] == paths[1:]
        first = h.pending.list(status=STATUS_SUBMITTED)
        by_path = {job.canonical_path: job for job in first}
        assert by_path["TV/row000.mkv"].status == STATUS_SUBMITTED
        assert len(rec.jobs) == 69
    finally:
        await h.aclose()


def test_e22_reconcile_candidates_selection(subarr_env, tmp_path):
    _db, store, _gens = _db_store_gens(tmp_path, "e22.db")
    plain_pending = store.enqueue("TV/pp.mkv", source="manual")
    plain_submitted = store.enqueue("TV/ps.mkv", source="manual")
    store.mark_submitted(plain_submitted.id, worker_id=None)
    handed_off_pending = store.enqueue("TV/hop.mkv", source="manual")
    _set_row(store, handed_off_pending.id, handed_off_from="w2")
    held_pending = store.enqueue("TV/hp.mkv", source="manual")
    _set_row(store, held_pending.id, worker_id="w2")
    handed_off_submitted = store.enqueue("TV/hos.mkv", source="manual")
    store.mark_submitted(handed_off_submitted.id, worker_id="w2")
    _set_row(store, handed_off_submitted.id, handed_off_from="w2")

    expected_ids = {handed_off_pending.id, held_pending.id, handed_off_submitted.id}
    candidates = store.reconcile_candidates()

    assert {c.id for c in candidates} == expected_ids
    assert plain_pending.id not in {c.id for c in candidates}
    assert plain_submitted.id not in {c.id for c in candidates}
    assert [c.id for c in candidates] == [j.id for j in store.list() if j.id in expected_ids]


@pytest.mark.asyncio
async def test_e23_multi_tick_readopts_handed_off_pending_row(subarr_env, tmp_path):
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2")],
        handlers={"w2": _control_handler(queued=["/media/TV/a.mkv"])},
        name="e23.db",
    )
    try:
        job = h.pending.enqueue("TV/a.mkv", source="gaps")
        _set_row(h.pending, job.id, handed_off_from="w2", handoff_count=1)
        assert job.id in {c.id for c in h.pending.reconcile_candidates()}

        n = await _control_feeder(h, _ControlSubmitRecorder(), target=0).tick()

        assert n == 0
        row = h.pending.get(job.id)
        assert row.status == STATUS_SUBMITTED
        assert row.worker_id == "w2"
        cancels = [r for r in h.request_log["w2"] if r.method == "POST" and r.url.path == "/queue/cancel"]
        assert cancels == []
    finally:
        await h.aclose()


@pytest.mark.asyncio
async def test_b11_gone_draining_worker_with_finished_job_completes_drain(subarr_env, tmp_path):
    # Re-review must-fix: a finished job on an unreachable worker must not stay
    # SUBMITTED, or the drain of that worker never completes.
    h = _ControlHarness(
        tmp_path,
        [_control_worker("primary"), _control_worker("w2", state="draining", remove_when_drained=True)],
        name="b11.db",
    )
    try:
        finished = h.submit("TV/Show/ep.mkv", "w2")  # conftest plants a fresh ep.en.srt
        ledger = h.provenance.record(canonical_path="TV/Show/ep.mkv", scan_id=None)

        assert await h.coordinator.worker_gone("w2") == 0
        assert h.pending.get(finished.id) is None
        completed, _outcome = h.fetchone(
            "SELECT completed_at, outcome FROM subs_generated WHERE id = ?",
            (ledger,),
        )
        assert completed is None  # left for the watcher

        changed = await h.control.drain_tick(queues={"primary": _queue_json()})
        assert changed is True
        assert [w.id for w in h.registry.workers] == ["primary"]
        assert h.pending.has_active() is False
    finally:
        await h.aclose()
