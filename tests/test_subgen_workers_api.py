# #674 / #679: HTTP API for listing/editing subgen workers, state control,
# stop-now, the pending hand-off action, health warnings, and telemetry count.
#
# Edge cases covered (one test per case):
# 01 GET single worker: one entry, exact key set, is_primary True,
#    url_managed_by_env False (SUBGEN_URL unset), version_mismatch None,
#    warnings [].
# 02 GET with SUBGEN_URL set in the env -> primary url_managed_by_env True.
# 03 GET two+ workers: reachable None for a never-probed worker, True after a
#    good probe, False + offline_since after a failed one, queue_cancel from
#    caps, held_count counts held rows, draining {"left": n} for a draining
#    worker with submitted jobs and None otherwise.
# 04 PUT adds a worker: probe_url reachable with queue+batch; saved active with
#    a fresh 8-hex id; replace_list probes it (recording, no success recorded)
#    -> health.is_eligible False; a successful post-save probe -> eligible True.
# 05 PUT reorder: swap two workers -> ids unchanged, a job submitted to w2 is
#    still submitted_for_worker("w2").
# 06 PUT omission: a worker with submitted jobs stays listed as "draining" with
#    remove_when_drained True; a worker with no jobs is gone from the registry.
# 07 PUT without "primary" -> 422 and nothing changes; the primary's url in the
#    body is ignored (settings url kept).
# 08 PUT removing the only other enabled worker while primary is disabled ->
#    422 "cannot remove the last enabled worker" and nothing changed.
# 09 Test endpoint: has_queue False -> refused mentions "/queue"; has_batch
#    False -> refused mentions "/batch"; unreachable -> refused None + error
#    names the cause (and a missing cause reads "transport"); worker_id
#    "primary" on vanilla subgen -> ok True; bad URL -> 422.
# 10 PUT refuses a new worker when the probe lacks /queue, lacks /batch, or is
#    unreachable (three cases, 422, nothing saved).
# 11 PUT and test endpoint refuse an extra worker while worker 1 lacks /queue
#    (caps.has_queue False) and while worker 1's caps are None.
# 12 Duplicates: "http://sg2:9000" vs "HTTP://SG2:9000/" refused (PUT 422,
#    test refused); primary URL refused; "http://sg2:80" vs "http://sg2"
#    refused; "/a" vs "/b" allowed; test with the owning worker_id is not a
#    duplicate; no probe is made for a duplicate.
# 13 URL change on a worker with a submitted job -> 422 (no probe); with no
#    jobs -> 200, health dropped before the post-save probe, probed.
# 14 Invalid level (0, -1, "2", true) and policy -> 422; state "draining" and
#    "bogus" on the state endpoint -> 422; unknown id on state and stop-now ->
#    404.
# 15 State endpoint: pause, resume; disable with no jobs -> "disabled";
#    disable with a submitted job -> "draining"; re-enable a disabled extra
#    worker while worker 1 lacks /queue -> 422 (and allowed with /queue).
# 16 stop-now returns {"moved": n} equal to the submitted jobs handed off.
# 17 Hand-off endpoint: unknown id 404; unassigned pending job 409; submitted
#    job 409; held job -> 200, worker_id None, handoff_count unchanged.
# 18 version_mismatch: different version -> both listed; different patch_rev
#    only -> both listed; same -> None; disabled worker ignored; never-probed
#    worker ignored.
# 19 Warnings boundary: exactly 24 h with held jobs -> one warning hours 24;
#    23 h 59 m -> none; 25 h without held jobs -> none; single worker -> [];
#    app_state missing stores -> [] (never raises).
# 20 /api/health/tasks has "subgen_worker_warnings": [] on a single worker and
#    the warning list on two workers.
# 21 Telemetry: build_payload().to_dict()["subgen_worker_count"] is 1 with one
#    worker and 2 with two (through make_default_stats_provider on app state);
#    payload key set still equals the updated locked set; missing state -> None.
# 22 Auth: is_path_bypassed is False for every new path; with basic auth enabled
#    the new GET/PUT/test/state/stop-now/hand-off routes answer 401 without
#    credentials.

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

_BASE_WALL = 1_800_000_000.0

_ENTRY_KEYS = {
    "id",
    "name",
    "url",
    "state",
    "level",
    "offline_policy",
    "path_overrides",
    "is_primary",
    "url_managed_by_env",
    "reachable",
    "offline_since",
    "version",
    "patch_rev",
    "queue_cancel",
    "draining",
    "held_count",
    "remove_when_drained",
}

_TEST_RESPONSE_KEYS = {"ok", "version", "error", "detail", "has_queue", "has_batch", "refused"}

_PRIMARY_NEEDS_QUEUE = "worker 1 must run subarr-subgen with /queue before an extra worker can be enabled"


def _quiesce(client):
    state = client.app.state
    for name in ("watcher", "queue_feeder", "subgen_watchdog"):
        task = getattr(state, name, None)
        if task is not None and hasattr(task, "stop"):
            client.portal.call(task.stop)


def _patch_pool_clients(monkeypatch):
    """The app's pool rebuild constructs a client for every non-primary worker
    with base_url=..., while conftest's stub constructor takes no args. Make a
    base_url-accepting subclass so PUT/state calls can rebuild the pool without
    touching the network."""
    from subarr import app as app_mod

    base = app_mod.SubgenClient

    class _PoolStub(base):
        def __init__(self, base_url=None):
            super().__init__()

    monkeypatch.setattr(app_mod, "SubgenClient", _PoolStub)


def _worker(
    wid,
    *,
    name=None,
    url=None,
    state="active",
    level=1,
    offline_policy="hand_off",
    path_overrides=None,
    remove_when_drained=False,
):
    from subarr.subgen_workers import Worker

    return Worker(
        id=wid,
        name=name or ("subgen" if wid == "primary" else wid),
        url=url or ("http://subgen.test:9000" if wid == "primary" else f"http://{wid}.test:9000"),
        state=state,
        level=level,
        offline_policy=offline_policy,
        path_overrides=dict(path_overrides or {}),
        remove_when_drained=remove_when_drained,
    )


def _set_workers(client, *workers):
    client.app.state.subgen_workers.replace(tuple(workers))


def _caps(**kw):
    from subarr.subgen_client import SubgenCapabilities

    base = dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version="v",
        is_subarr_subgen=True,
    )
    return dataclasses.replace(base, **kw)


def _unreachable_caps(reason="refused"):
    from subarr.subgen_client import SubgenCapabilities

    return SubgenCapabilities.unreachable(reason)


def _record_probe(state, worker_id, caps=None, **kw):
    if caps is None:
        caps = _caps(**kw)
    state.worker_health.record_probe(worker_id, caps)
    return caps


def _stub_probe(monkeypatch, result, calls=None):
    from subarr.routers import subgen_workers as rw

    async def _probe(url):
        if calls is not None:
            calls.append(url)
        value = result(url) if callable(result) else result
        if isinstance(value, list):
            value = value.pop(0)
        return value

    monkeypatch.setattr(rw, "probe_url", _probe)


def _forbid_probe(monkeypatch):
    from subarr.routers import subgen_workers as rw

    async def _probe(url):
        raise AssertionError(f"unexpected probe of {url}")

    monkeypatch.setattr(rw, "probe_url", _probe)


def _override_probe_now(client, monkeypatch, *, record_success=False, calls=None, seen=None):
    state = client.app.state
    calls = calls if calls is not None else []
    seen = seen if seen is not None else []

    async def _probe_now(worker_id):
        seen.append(state.worker_health.is_eligible(worker_id))
        calls.append(worker_id)
        if record_success:
            state.worker_health.record_probe(worker_id, _caps())

    monkeypatch.setattr(state.worker_control, "_probe_now", _probe_now)
    return calls, seen


def _entry(worker, **overrides):
    from subarr.subgen_workers import worker_to_dict

    d = worker_to_dict(worker)
    d.pop("state", None)
    d.pop("remove_when_drained", None)
    d.update(overrides)
    return d


def _new_entry(name, url, **overrides):
    d = {"name": name, "url": url, "level": 1, "offline_policy": "hand_off"}
    d.update(overrides)
    return d


def _current_entry(client, worker_id, **overrides):
    return _entry(client.app.state.subgen_workers.get(worker_id), **overrides)


def _hold(store, path, worker_id, *, handoff_count=0):
    job = store.enqueue(path, source="manual")
    store._conn.execute(
        "UPDATE pending_queue SET worker_id = ?, handoff_count = ? WHERE id = ?",
        (worker_id, handoff_count, job.id),
    )
    return store.get(job.id)


def _submit(store, path, worker_id, *, handoff_count=0):
    from subarr.subgen_workers import storage_worker_id

    job = store.enqueue(path, source="manual")
    store.mark_submitted(job.id, worker_id=storage_worker_id(worker_id), generation=1)
    if handoff_count:
        store._conn.execute(
            "UPDATE pending_queue SET handoff_count = ? WHERE id = ?",
            (handoff_count, job.id),
        )
    return store.get(job.id)


# ── 01. GET single worker ───────────────────────────────────────────


def test_01_get_single_worker_shape(app_with_stub, monkeypatch):
    from subarr import config

    monkeypatch.delenv("SUBGEN_URL", raising=False)
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _record_probe(state, "primary", version="v1")

    r = c.get("/api/subgen/workers")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"workers", "version_mismatch", "warnings"}
    assert body["version_mismatch"] is None
    assert body["warnings"] == []
    assert len(body["workers"]) == 1
    entry = body["workers"][0]
    assert set(entry) == _ENTRY_KEYS
    assert entry["id"] == "primary"
    assert entry["name"] == "subgen"
    assert entry["url"] == config.settings.subgen_url
    assert entry["state"] == "active"
    assert entry["level"] == 1
    assert entry["offline_policy"] == "hand_off"
    assert entry["path_overrides"] == {}
    assert entry["is_primary"] is True
    assert entry["url_managed_by_env"] is False
    assert entry["reachable"] is True
    assert entry["offline_since"] is None
    assert entry["version"] == "v1"
    assert entry["patch_rev"] is None
    assert entry["queue_cancel"] is False
    assert entry["draining"] is None
    assert entry["held_count"] == 0
    assert entry["remove_when_drained"] is False


# ── 02. SUBGEN_URL env flag ─────────────────────────────────────────


def test_02_get_primary_url_managed_by_env(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    monkeypatch.setenv("SUBGEN_URL", "http://subgen.test:9000")

    r = c.get("/api/subgen/workers")
    assert r.status_code == 200
    primary = r.json()["workers"][0]
    assert primary["is_primary"] is True
    assert primary["url_managed_by_env"] is True


# ── 03. GET two+ workers health/caps/held/draining ──────────────────


def test_03_get_workers_health_held_and_draining(app_with_stub):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
        _worker("w3", name="Never Probed"),
        _worker("w4", name="Down GPU"),
        _worker("w5", name="Draining GPU", state="draining"),
    )

    _record_probe(state, "primary", version="1")
    _record_probe(
        state,
        "w2",
        _caps(version="2", subarr_subgen_patch_rev="r2", queue_cancel=True),
    )
    _record_probe(state, "w4", version="4")
    state.worker_health.record_probe("w4", _unreachable_caps("refused"), now_wall=1234.5)

    store = state.pending_queue
    _hold(store, "TV/Show/held-a.mkv", "w2")
    _hold(store, "TV/Show/held-b.mkv", "w2")
    _submit(store, "TV/Show/sub-a.mkv", "w5")
    _submit(store, "TV/Show/sub-b.mkv", "w5")

    r = c.get("/api/subgen/workers")
    assert r.status_code == 200
    workers = r.json()["workers"]
    assert [w["id"] for w in workers] == ["primary", "w2", "w3", "w4", "w5"]
    by_id = {w["id"]: w for w in workers}
    for entry in workers:
        assert set(entry) == _ENTRY_KEYS

    assert by_id["primary"]["reachable"] is True
    assert by_id["primary"]["version"] == "1"
    assert by_id["primary"]["held_count"] == 0
    assert by_id["primary"]["draining"] is None

    assert by_id["w2"]["reachable"] is True
    assert by_id["w2"]["offline_since"] is None
    assert by_id["w2"]["version"] == "2"
    assert by_id["w2"]["patch_rev"] == "r2"
    assert by_id["w2"]["queue_cancel"] is True
    assert by_id["w2"]["held_count"] == 2
    assert by_id["w2"]["draining"] is None

    assert by_id["w3"]["reachable"] is None
    assert by_id["w3"]["offline_since"] is None
    assert by_id["w3"]["version"] is None
    assert by_id["w3"]["patch_rev"] is None
    assert by_id["w3"]["queue_cancel"] is False

    assert by_id["w4"]["reachable"] is False
    assert by_id["w4"]["offline_since"] == 1234.5
    assert by_id["w4"]["version"] == "4"
    assert by_id["w4"]["draining"] is None

    assert by_id["w5"]["state"] == "draining"
    assert by_id["w5"]["draining"] == {"left": 2}
    assert by_id["w5"]["held_count"] == 0


# ── 04. PUT adds a worker + post-save probe ─────────────────────────


def test_04a_put_adds_worker_and_probes_without_success(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _record_probe(state, "primary")
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(version="2026.1"), calls)
    probe_calls, seen = _override_probe_now(c, monkeypatch)

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _new_entry(
                "Second GPU",
                "http://w2.test:9000",
                level=2,
                offline_policy="keep",
                path_overrides={"/a": "/b"},
            ),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    workers = r.json()["workers"]
    assert workers[0]["id"] == "primary"
    new = workers[1]
    assert len(new["id"]) == 8
    assert all(ch in "0123456789abcdef" for ch in new["id"])
    assert new["id"] not in {"primary", "w2"}
    assert new["name"] == "Second GPU"
    assert new["url"] == "http://w2.test:9000"
    assert new["state"] == "active"
    assert new["level"] == 2
    assert new["offline_policy"] == "keep"
    assert new["path_overrides"] == {"/a": "/b"}
    assert new["remove_when_drained"] is False
    assert calls == ["http://w2.test:9000"]
    assert probe_calls == [new["id"]]
    assert seen == [False]
    assert state.worker_health.is_eligible(new["id"]) is False
    assert state.subgen_workers.get(new["id"]).state == "active"


def test_04b_put_added_worker_eligible_after_successful_probe(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _record_probe(state, "primary")
    _stub_probe(monkeypatch, _caps(version="2026.1"))
    probe_calls, seen = _override_probe_now(c, monkeypatch, record_success=True)

    body = {"workers": [_current_entry(c, "primary"), _new_entry("Second GPU", "http://w2.test:9000")]}
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    new = r.json()["workers"][1]
    assert probe_calls == [new["id"]]
    assert seen == [False]
    assert state.worker_health.is_eligible(new["id"]) is True
    assert new["reachable"] is True
    assert new["version"] == "v"


# ── 05. PUT reorder ─────────────────────────────────────────────────


def test_05_put_reorder_keeps_ids_and_submitted_owner(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    job = _submit(state.pending_queue, "TV/Show/a.mkv", "w2")
    _forbid_probe(monkeypatch)

    body = {
        "workers": [
            _current_entry(c, "w2"),
            _current_entry(c, "primary"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    assert [w["id"] for w in r.json()["workers"]] == ["w2", "primary"]
    assert [w.id for w in state.subgen_workers.workers] == ["w2", "primary"]
    assert [j.id for j in state.pending_queue.submitted_for_worker("w2")] == [job.id]
    assert state.pending_queue.submitted_for_worker("w2")[0].worker_id == "w2"


# ── 06. PUT omission: draining vs removed ───────────────────────────


def test_06_put_omission_drains_busy_worker_and_removes_idle(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Busy GPU"),
        _worker("w3", name="Idle GPU"),
    )
    _submit(state.pending_queue, "TV/Show/a.mkv", "w2")
    _forbid_probe(monkeypatch)

    r = c.put("/api/subgen/workers", json={"workers": [_current_entry(c, "primary")]})
    assert r.status_code == 200
    workers = r.json()["workers"]
    assert [w["id"] for w in workers] == ["primary", "w2"]
    by_id = {w["id"]: w for w in workers}
    assert by_id["w2"]["state"] == "draining"
    assert by_id["w2"]["remove_when_drained"] is True
    assert by_id["w2"]["draining"] == {"left": 1}
    assert "w3" not in by_id
    with pytest.raises(KeyError):
        state.subgen_workers.get("w3")
    assert state.subgen_workers.get("w2").remove_when_drained is True


# ── 07. PUT without primary + primary url ignored ──────────────────


def test_07a_put_without_primary_refused(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2"),
    )
    _forbid_probe(monkeypatch)
    before = state.subgen_workers.workers

    r = c.put("/api/subgen/workers", json={"workers": [_current_entry(c, "w2")]})
    assert r.status_code == 422
    assert r.json()["detail"] == "the primary worker cannot be removed"
    assert state.subgen_workers.workers == before


def test_07b_put_ignores_primary_body_url(app_with_stub, monkeypatch):
    from subarr import config

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _forbid_probe(monkeypatch)

    body = {
        "workers": [
            _current_entry(c, "primary", url="http://evil.test:9999"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    entry = r.json()["workers"][0]
    assert entry["url"] == config.settings.subgen_url
    assert state.subgen_workers.get("primary").url == config.settings.subgen_url


# ── 08. removing the last enabled worker ────────────────────────────


def test_08_put_cannot_remove_last_enabled_worker_if_primary_disabled(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", state="disabled", url="http://subgen.test:9000"),
        _worker("w2", state="active"),
    )
    _forbid_probe(monkeypatch)
    before = state.subgen_workers.workers

    r = c.put("/api/subgen/workers", json={"workers": [_current_entry(c, "primary")]})
    assert r.status_code == 422
    assert r.json()["detail"] == "cannot remove the last enabled worker"
    assert state.subgen_workers.workers == before


# ── 09. Test endpoint refusals / vanilla primary / URL validation ───


def test_09_test_endpoint_matrix(app_with_stub, monkeypatch):
    from subarr.routers import onboarding

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _record_probe(state, "primary")
    calls: list[str] = []
    _stub_probe(
        monkeypatch,
        [
            _caps(has_queue=False, has_batch=True, is_subarr_subgen=False, version="v1"),
            _caps(has_queue=True, has_batch=False, is_subarr_subgen=True, version="v2"),
            dataclasses.replace(
                _caps(),
                reachable=False,
                has_queue=False,
                has_batch=False,
                is_subarr_subgen=False,
                version=None,
                probe_failure="refused",
            ),
            dataclasses.replace(
                _caps(),
                reachable=False,
                has_queue=False,
                has_batch=False,
                is_subarr_subgen=False,
                version=None,
                probe_failure=None,
            ),
            _caps(version="v3", is_subarr_subgen=True),
            _caps(
                reachable=True,
                has_queue=False,
                has_batch=False,
                is_subarr_subgen=False,
                version="vanilla1",
            ),
        ],
        calls,
    )

    r = c.post("/api/subgen/workers/test", json={"url": "http://sg2.test:9000"})
    assert r.status_code == 200
    d = r.json()
    assert set(d) == _TEST_RESPONSE_KEYS
    assert d["ok"] is False
    assert d["refused"] and "/queue" in d["refused"]
    assert d["error"] == d["refused"]
    assert d["detail"] == "vanilla (compat mode)"
    assert d["has_queue"] is False
    assert d["has_batch"] is True
    assert d["version"] == "v1"

    d = c.post("/api/subgen/workers/test", json={"url": "http://sg2.test:9000"}).json()
    assert d["ok"] is False
    assert d["refused"] and "/batch" in d["refused"]
    assert d["error"] == d["refused"]
    assert d["detail"] == "subarr-subgen"
    assert d["has_queue"] is True
    assert d["has_batch"] is False

    d = c.post("/api/subgen/workers/test", json={"url": "http://sg2.test:9000"}).json()
    assert d["ok"] is False
    assert d["refused"] is None
    assert d["error"] == "subgen not reachable at this URL (refused)"
    assert d["detail"] == onboarding.probe_failure_hint("refused")
    assert d["has_queue"] is False and d["has_batch"] is False
    assert d["version"] is None

    d = c.post("/api/subgen/workers/test", json={"url": "http://sg2.test:9000"}).json()
    assert d["error"] == "subgen not reachable at this URL (transport)"
    assert d["detail"] == onboarding.probe_failure_hint("transport")

    d = c.post("/api/subgen/workers/test", json={"url": "http://sg2.test:9000"}).json()
    assert d["ok"] is True
    assert d["refused"] is None
    assert d["error"] is None
    assert d["detail"] == "subarr-subgen"
    assert d["version"] == "v3"

    d = c.post(
        "/api/subgen/workers/test",
        json={"url": "http://vanilla.test:9000", "worker_id": "primary"},
    ).json()
    assert d["ok"] is True
    assert d["refused"] is None
    assert d["error"] is None
    assert d["detail"] == "vanilla (compat mode)"
    assert d["has_queue"] is False
    assert d["has_batch"] is False
    assert d["version"] == "vanilla1"
    assert len(calls) == 6

    r = c.post("/api/subgen/workers/test", json={"url": "ftp://bad"})
    assert r.status_code == 422
    from subarr import subgen_workers

    with pytest.raises(subgen_workers.WorkerConfigError) as excinfo:
        subgen_workers._validate_url("ftp://bad", "test")
    assert r.json()["detail"] == str(excinfo.value)
    assert len(calls) == 6


# ── 10. PUT refuses a new worker with a bad probe ───────────────────


def test_10_put_refuses_new_worker_when_probe_bad(app_with_stub, monkeypatch):
    from subarr import config_store

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _record_probe(state, "primary")
    _override_probe_now(c, monkeypatch)
    probe_calls: list[str] = []
    _stub_probe(
        monkeypatch,
        [
            _caps(has_queue=False, has_batch=True, is_subarr_subgen=False),
            _caps(has_queue=True, has_batch=False, is_subarr_subgen=True),
            dataclasses.replace(
                _caps(),
                reachable=False,
                has_queue=False,
                has_batch=False,
                is_subarr_subgen=False,
                version=None,
                probe_failure="refused",
            ),
        ],
        probe_calls,
    )
    body = {
        "workers": [
            _current_entry(c, "primary"),
            _new_entry("Second GPU", "http://w2.test:9000"),
        ]
    }

    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert "/queue" in r.json()["detail"]
    assert "cannot add or change worker 'Second GPU'" in r.json()["detail"]

    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert "/batch" in r.json()["detail"]

    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail == ("cannot add or change worker 'Second GPU': subgen not reachable at this URL (refused)")

    assert len(probe_calls) == 3
    assert [w.id for w in state.subgen_workers.workers] == ["primary"]
    assert "subgen_workers" not in config_store.load_overrides()


# ── 11. extra worker refused while worker 1 lacks /queue or caps None ─


def test_11_primary_must_have_queue_before_extra_worker(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _stub_probe(monkeypatch, _caps(version="v", is_subarr_subgen=True))
    put_body = {
        "workers": [
            _current_entry(c, "primary"),
            _new_entry("Second GPU", "http://w2.test:9000"),
        ]
    }

    state.worker_health.drop("primary")
    state.worker_health.record_probe("primary", _caps(has_queue=False))

    r = c.put("/api/subgen/workers", json=put_body)
    assert r.status_code == 422
    assert r.json()["detail"] == _PRIMARY_NEEDS_QUEUE

    d = c.post("/api/subgen/workers/test", json={"url": "http://w2.test:9000"}).json()
    assert d["ok"] is False
    assert d["refused"] == _PRIMARY_NEEDS_QUEUE
    assert d["error"] == _PRIMARY_NEEDS_QUEUE

    state.worker_health.drop("primary")

    r = c.put("/api/subgen/workers", json=put_body)
    assert r.status_code == 422
    assert r.json()["detail"] == _PRIMARY_NEEDS_QUEUE

    d = c.post("/api/subgen/workers/test", json={"url": "http://w2.test:9000"}).json()
    assert d["ok"] is False
    assert d["refused"] == _PRIMARY_NEEDS_QUEUE
    assert [w.id for w in state.subgen_workers.workers] == ["primary"]


# ── 12. Duplicate URLs / normalisation ──────────────────────────────


def test_12a_duplicate_url_normalisation_refused_no_probe(app_with_stub, monkeypatch):
    from subarr.routers import subgen_workers as rw

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://sg2:9000"),
    )
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(), calls)

    assert rw.normalise_url("HTTP://SG2:9000/") == rw.normalise_url("http://sg2:9000")
    assert rw.normalise_url("http://sg2:80") == rw.normalise_url("http://sg2")
    assert rw.normalise_url("https://sg2:443/") == rw.normalise_url("https://sg2")
    assert rw.normalise_url("http://sg2:9000/a") != rw.normalise_url("http://sg2:9000/b")
    assert rw.normalise_url("http://sg2:9000/A") != rw.normalise_url("http://sg2:9000/a")

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2"),
            _new_entry("Dup", "HTTP://SG2:9000/"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "this URL is already used by worker 'Second GPU'"
    assert calls == []

    r = c.post("/api/subgen/workers/test", json={"url": "HTTP://SG2:9000/"})
    assert r.status_code == 200
    d = r.json()
    assert set(d) == _TEST_RESPONSE_KEYS
    assert d["ok"] is False
    assert d["refused"] == "this URL is already used by worker 'Second GPU'"
    assert d["error"] == d["refused"]
    assert d["version"] is None
    assert d["detail"] is None
    assert d["has_queue"] is None
    assert d["has_batch"] is None
    assert calls == []
    assert [w.id for w in state.subgen_workers.workers] == ["primary", "w2"]


def test_12b_duplicate_primary_url_refused(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(), calls)

    r = c.post("/api/subgen/workers/test", json={"url": "http://subgen.test:9000"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is False
    assert d["refused"] == "this URL is already used by worker 'subgen'"
    assert calls == []

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _new_entry("Dup", "http://subgen.test:9000"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "this URL is already used by worker 'subgen'"
    assert calls == []
    assert [w.id for w in state.subgen_workers.workers] == ["primary"]


def test_12c_duplicate_default_port_refused(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://sg2"),
    )
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(), calls)

    r = c.post("/api/subgen/workers/test", json={"url": "http://sg2:80"})
    assert r.status_code == 200
    assert r.json()["refused"] == "this URL is already used by worker 'Second GPU'"
    assert calls == []

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2"),
            _new_entry("Dup", "http://sg2:80"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "this URL is already used by worker 'Second GPU'"
    assert calls == []
    assert [w.id for w in state.subgen_workers.workers] == ["primary", "w2"]


def test_12d_different_paths_allowed(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://sg2:9000/a"),
    )
    _record_probe(state, "primary")
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(), calls)
    _override_probe_now(c, monkeypatch)

    d = c.post("/api/subgen/workers/test", json={"url": "http://sg2:9000/b"}).json()
    assert d["ok"] is True
    assert d["refused"] is None
    assert calls == ["http://sg2:9000/b"]

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2"),
            _new_entry("Path B", "http://sg2:9000/b"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    workers = r.json()["workers"]
    assert [w["url"] for w in workers if w["id"] != "primary"] == [
        "http://sg2:9000/a",
        "http://sg2:9000/b",
    ]


def test_12e_test_endpoint_own_worker_id_is_not_duplicate(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://sg2:9000"),
    )
    _record_probe(state, "primary")
    calls: list[str] = []
    _stub_probe(monkeypatch, _caps(version="v9"), calls)

    r = c.post(
        "/api/subgen/workers/test",
        json={"url": "http://sg2:9000", "worker_id": "w2"},
    )
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["refused"] is None
    assert d["error"] is None
    assert d["version"] == "v9"
    assert calls == ["http://sg2:9000"]

    # Without the owning worker_id the same URL is refused and never probed.
    calls2: list[str] = []
    _stub_probe(monkeypatch, _caps(), calls2)
    r = c.post("/api/subgen/workers/test", json={"url": "http://sg2:9000"})
    assert r.json()["refused"] == "this URL is already used by worker 'Second GPU'"
    assert calls2 == []


# ── 13. URL change: jobs guard, health drop + probe ─────────────────


def test_13a_url_change_refused_when_worker_has_submitted_job(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://w2.test:9000"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2", version="old")
    _submit(state.pending_queue, "TV/Show/a.mkv", "w2")
    _forbid_probe(monkeypatch)

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2", url="http://w2-new.test:9000"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "drain this worker before changing its URL"
    assert state.worker_health.is_eligible("w2") is True
    assert state.subgen_workers.get("w2").url == "http://w2.test:9000"


def test_13b_url_change_ok_drops_health_then_probes(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", url="http://w2.test:9000"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2", version="old")
    probe_calls: list[str] = []
    _stub_probe(monkeypatch, _caps(version="new"), probe_calls)
    post_calls, seen = _override_probe_now(c, monkeypatch)

    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2", url="http://w2-new.test:9000"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200
    assert probe_calls == ["http://w2-new.test:9000"]
    assert post_calls == ["w2"]
    assert seen == [False]
    assert state.worker_health.is_eligible("w2") is False
    assert state.subgen_workers.get("w2").url == "http://w2-new.test:9000"


# ── 14. Invalid level/policy/state/unknown id ───────────────────────


def test_14_invalid_fields_and_unknown_ids(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2"),
    )
    _forbid_probe(monkeypatch)
    before = state.subgen_workers.workers

    for bad_level in (0, -1, "2", True):
        body = {
            "workers": [
                _current_entry(c, "primary", level=bad_level),
                _current_entry(c, "w2"),
            ]
        }
        r = c.put("/api/subgen/workers", json=body)
        assert r.status_code == 422, bad_level
        assert "level must be an integer >= 1" in r.json()["detail"]

    body = {
        "workers": [
            _current_entry(c, "primary", offline_policy="bogus"),
            _current_entry(c, "w2"),
        ]
    }
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert "offline_policy must be one of" in r.json()["detail"]
    assert state.subgen_workers.workers == before

    r = c.post("/api/subgen/workers/w2/state", json={"state": "draining"})
    assert r.status_code == 422
    r = c.post("/api/subgen/workers/w2/state", json={"state": "bogus"})
    assert r.status_code == 422

    r = c.post("/api/subgen/workers/nope/state", json={"state": "active"})
    assert r.status_code == 404
    assert r.json()["detail"] == "unknown worker"
    r = c.post("/api/subgen/workers/nope/stop-now")
    assert r.status_code == 404
    assert r.json()["detail"] == "unknown worker"
    assert state.subgen_workers.workers == before


# ── 15. State endpoint ──────────────────────────────────────────────


def test_15a_state_pause_then_resume(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2")

    r = c.post("/api/subgen/workers/w2/state", json={"state": "paused"})
    assert r.status_code == 200
    d = r.json()
    assert set(d) == _ENTRY_KEYS
    assert d["id"] == "w2"
    assert d["state"] == "paused"
    assert state.subgen_workers.get("w2").state == "paused"

    r = c.post("/api/subgen/workers/w2/state", json={"state": "active"})
    assert r.status_code == 200
    assert r.json()["state"] == "active"
    assert state.subgen_workers.get("w2").state == "active"


def test_15b_state_disable_idle_worker(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2")

    r = c.post("/api/subgen/workers/w2/state", json={"state": "disabled"})
    assert r.status_code == 200
    assert r.json()["state"] == "disabled"
    assert state.subgen_workers.get("w2").state == "disabled"


def test_15c_state_disable_busy_worker_drains(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2")
    _submit(state.pending_queue, "TV/Show/a.mkv", "w2")

    r = c.post("/api/subgen/workers/w2/state", json={"state": "disabled"})
    assert r.status_code == 200
    d = r.json()
    assert d["state"] == "draining"
    assert d["draining"] == {"left": 1}
    assert state.subgen_workers.get("w2").state == "draining"


def test_15d_state_re_enable_refused_when_primary_lacks_queue(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", state="disabled"),
    )
    _forbid_probe(monkeypatch)
    _record_probe(state, "primary", has_queue=False)

    for requested in ("active", "paused"):
        r = c.post("/api/subgen/workers/w2/state", json={"state": requested})
        assert r.status_code == 422
        assert r.json()["detail"] == _PRIMARY_NEEDS_QUEUE
        assert state.subgen_workers.get("w2").state == "disabled"

    state.worker_health.drop("primary")
    r = c.post("/api/subgen/workers/w2/state", json={"state": "active"})
    assert r.status_code == 422
    assert r.json()["detail"] == _PRIMARY_NEEDS_QUEUE
    assert state.subgen_workers.get("w2").state == "disabled"


def test_15e_state_re_enable_allowed_when_primary_has_queue(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", state="disabled"),
    )
    _record_probe(state, "primary")
    probe_calls, _seen = _override_probe_now(c, monkeypatch)

    r = c.post("/api/subgen/workers/w2/state", json={"state": "active"})
    assert r.status_code == 200
    assert r.json()["state"] == "active"
    assert probe_calls == ["w2"]
    assert state.subgen_workers.get("w2").state == "active"


# ── 16. stop-now ────────────────────────────────────────────────────


def test_16_stop_now_returns_moved_count(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    _record_probe(state, "primary")
    _record_probe(state, "w2", queue_cancel=False)
    store = state.pending_queue
    submitted = [
        _submit(store, "TV/Show/a.mkv", "w2"),
        _submit(store, "TV/Show/b.mkv", "w2"),
    ]
    held = _hold(store, "TV/Show/held.mkv", "w2")

    r = c.post("/api/subgen/workers/w2/stop-now")
    assert r.status_code == 200
    assert r.json() == {"moved": 2}
    for job in submitted:
        row = store.get(job.id)
        assert row.status == "pending"
        assert row.worker_id is None
        assert row.handed_off_from == "w2"
    held_row = store.get(held.id)
    assert held_row.status == "pending"
    assert held_row.worker_id is None
    assert state.subgen_workers.get("w2").state == "disabled"


# ── 17. hand-off endpoint ───────────────────────────────────────────


def test_17_hand_off_endpoint(app_with_stub):
    c = app_with_stub
    _quiesce(c)
    store = c.app.state.pending_queue

    r = c.post("/api/queue/pending/nope/hand-off")
    assert r.status_code == 404
    assert r.json()["detail"] == "pending job 'nope' not found"

    unassigned = store.enqueue("TV/Show/free.mkv", source="manual")
    r = c.post(f"/api/queue/pending/{unassigned.id}/hand-off")
    assert r.status_code == 409
    assert r.json()["detail"] == "job is not held for a worker"

    submitted = _submit(store, "TV/Show/submitted.mkv", "w2")
    r = c.post(f"/api/queue/pending/{submitted.id}/hand-off")
    assert r.status_code == 409
    assert r.json()["detail"] == "job is not held for a worker"

    held = _hold(store, "TV/Show/held.mkv", "w2", handoff_count=3)
    r = c.post(f"/api/queue/pending/{held.id}/hand-off")
    assert r.status_code == 200
    d = r.json()
    assert d["id"] == held.id
    assert d["worker_id"] is None
    assert d["status"] == "pending"
    assert d["handoff_count"] == 3
    assert store.get(held.id).worker_id is None
    assert store.get(held.id).handoff_count == 3


# ── 18. version_mismatch ────────────────────────────────────────────


def test_18_version_mismatch(app_with_stub):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )

    state.worker_health.record_probe("primary", _caps(version="1", subarr_subgen_patch_rev="r1"))
    state.worker_health.record_probe("w2", _caps(version="2", subarr_subgen_patch_rev="r1"))
    vm = c.get("/api/subgen/workers").json()["version_mismatch"]
    assert vm == [
        {"id": "primary", "name": "Primary GPU", "version": "1", "patch_rev": "r1"},
        {"id": "w2", "name": "Second GPU", "version": "2", "patch_rev": "r1"},
    ]

    state.worker_health.record_probe("primary", _caps(version="1", subarr_subgen_patch_rev="r1"))
    state.worker_health.record_probe("w2", _caps(version="1", subarr_subgen_patch_rev="r2"))
    vm = c.get("/api/subgen/workers").json()["version_mismatch"]
    assert vm == [
        {"id": "primary", "name": "Primary GPU", "version": "1", "patch_rev": "r1"},
        {"id": "w2", "name": "Second GPU", "version": "1", "patch_rev": "r2"},
    ]

    state.worker_health.record_probe("primary", _caps(version="1", subarr_subgen_patch_rev="r1"))
    state.worker_health.record_probe("w2", _caps(version="1", subarr_subgen_patch_rev="r1"))
    assert c.get("/api/subgen/workers").json()["version_mismatch"] is None

    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", state="disabled"),
    )
    state.worker_health.record_probe("primary", _caps(version="1", subarr_subgen_patch_rev="r1"))
    state.worker_health.record_probe("w2", _caps(version="9", subarr_subgen_patch_rev="r9"))
    assert c.get("/api/subgen/workers").json()["version_mismatch"] is None

    _set_workers(
        c,
        _worker("primary", name="Primary GPU", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    state.worker_health.drop("w2")
    state.worker_health.record_probe("primary", _caps(version="1", subarr_subgen_patch_rev="r1"))
    assert c.get("/api/subgen/workers").json()["version_mismatch"] is None


# ── 19. warnings boundary ───────────────────────────────────────────


def test_19a_warnings_boundary(app_with_stub, monkeypatch):
    from subarr.routers import subgen_workers as rw

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    state.worker_health.record_probe("w2", _unreachable_caps("refused"), now_wall=_BASE_WALL)
    job = _hold(state.pending_queue, "TV/Show/held.mkv", "w2")

    now = [_BASE_WALL + 86400]
    monkeypatch.setattr(rw, "wall_now", lambda: now[0])

    warnings = c.get("/api/subgen/workers").json()["warnings"]
    assert warnings == [{"worker_id": "w2", "kind": "gone_with_held_jobs", "hours": 24}]

    now[0] = _BASE_WALL + 86340
    assert c.get("/api/subgen/workers").json()["warnings"] == []

    state.pending_queue.release_hold(job.id)
    now[0] = _BASE_WALL + 90000
    assert c.get("/api/subgen/workers").json()["warnings"] == []


def test_19b_warnings_single_worker_and_missing_state(app_with_stub, monkeypatch):
    from subarr.routers import subgen_workers as rw

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    state.worker_health.record_probe("primary", _unreachable_caps("refused"), now_wall=_BASE_WALL)
    _hold(state.pending_queue, "TV/Show/held.mkv", "primary")
    monkeypatch.setattr(rw, "wall_now", lambda: _BASE_WALL + 90000)

    assert c.get("/api/subgen/workers").json()["warnings"] == []
    assert rw.worker_warnings(SimpleNamespace()) == []


# ── 20. /api/health/tasks warnings key ──────────────────────────────


def test_20_health_tasks_warnings_single_and_multi(app_with_stub, monkeypatch):
    from subarr.routers import subgen_workers as rw

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    r = c.get("/api/health/tasks")
    assert r.status_code == 200
    assert r.json()["subgen_worker_warnings"] == []

    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU"),
    )
    state.worker_health.record_probe("w2", _unreachable_caps("refused"), now_wall=_BASE_WALL)
    _hold(state.pending_queue, "TV/Show/held.mkv", "w2")
    monkeypatch.setattr(rw, "wall_now", lambda: _BASE_WALL + 86400)

    r = c.get("/api/health/tasks")
    assert r.status_code == 200
    assert r.json()["subgen_worker_warnings"] == [
        {"worker_id": "w2", "kind": "gone_with_held_jobs", "hours": 24}
    ]


# ── 21. telemetry worker count ──────────────────────────────────────


def test_21_telemetry_subgen_worker_count(app_with_stub, tmp_path):
    from test_telemetry import _EXPECTED_PAYLOAD_KEYS

    from subarr import telemetry as telemetry_mod
    from subarr.migrate import run_migrations

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    db = tmp_path / "telemetry.db"
    run_migrations(db)

    provider = telemetry_mod.make_default_stats_provider(state)
    assert provider()["subgen_worker_count"] == 1
    collector = telemetry_mod.TelemetryCollector(
        db_path=db,
        endpoint="",
        subarr_version="v1.0.0",
        stats_provider=provider,
        subgen_caps_provider=lambda: _caps(),
    )
    d = collector.build_payload().to_dict()
    assert d["subgen_worker_count"] == 1
    assert set(d) == _EXPECTED_PAYLOAD_KEYS

    _set_workers(
        c,
        _worker("primary", url="http://subgen.test:9000"),
        _worker("w2", name="Second GPU", state="disabled"),
    )
    provider2 = telemetry_mod.make_default_stats_provider(state)
    assert provider2()["subgen_worker_count"] == 2
    collector2 = telemetry_mod.TelemetryCollector(
        db_path=db,
        endpoint="",
        subarr_version="v1.0.0",
        stats_provider=provider2,
        subgen_caps_provider=lambda: _caps(),
    )
    d2 = collector2.build_payload().to_dict()
    assert d2["subgen_worker_count"] == 2
    assert set(d2) == _EXPECTED_PAYLOAD_KEYS

    missing = telemetry_mod.make_default_stats_provider(SimpleNamespace())
    assert missing()["subgen_worker_count"] is None


# ── 22. auth ────────────────────────────────────────────────────────


def test_22_auth_rejects_unauthenticated_new_routes():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from subarr.auth import BasicAuthMiddleware, is_path_bypassed
    from subarr.routers import queue as r_queue
    from subarr.routers import subgen_workers as rw

    paths = [
        "/api/subgen/workers",
        "/api/subgen/workers/test",
        "/api/subgen/workers/primary/state",
        "/api/subgen/workers/primary/stop-now",
        "/api/queue/pending/x/hand-off",
    ]
    for path in paths:
        assert is_path_bypassed(path) is False

    app = FastAPI()
    app.add_middleware(BasicAuthMiddleware, user="admin", password="hunter2")
    app.include_router(rw.router)
    app.include_router(r_queue.router)
    c = TestClient(app)

    requests = [
        ("GET", "/api/subgen/workers", None),
        ("PUT", "/api/subgen/workers", {"workers": []}),
        ("POST", "/api/subgen/workers/test", {"url": "http://sg2:9000"}),
        ("POST", "/api/subgen/workers/primary/state", {"state": "active"}),
        ("POST", "/api/subgen/workers/primary/stop-now", None),
        ("POST", "/api/queue/pending/x/hand-off", None),
    ]
    for method, path, payload in requests:
        r = c.request(method, path, json=payload)
        assert r.status_code == 401, (method, path)
        assert r.headers["www-authenticate"].startswith("Basic realm=")


# ── 23. PUT is re-based on the registry under the control lock ─────
# The list is built before the pre-save probe is awaited; anything that
# changed during the probe (a pause, a finished drain) must win.


def test_23a_put_keeps_state_changed_during_probe(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2"))
    _record_probe(state, "primary")
    _override_probe_now(c, monkeypatch)
    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2"),
            _new_entry("Third GPU", "http://w3.test:9000"),
        ]
    }

    def _pause_w2_then_answer(url):
        _set_workers(c, _worker("primary"), _worker("w2", state="paused"))
        return _caps()

    _stub_probe(monkeypatch, _pause_w2_then_answer)
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 200, r.text
    assert state.subgen_workers.get("w2").state == "paused"
    assert len(state.subgen_workers.workers) == 3


def test_23b_put_refuses_worker_removed_during_probe(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2", state="draining", remove_when_drained=True))
    _record_probe(state, "primary")
    _override_probe_now(c, monkeypatch)
    body = {
        "workers": [
            _current_entry(c, "primary"),
            _current_entry(c, "w2"),
            _new_entry("Third GPU", "http://w3.test:9000"),
        ]
    }

    def _finish_drain_then_answer(url):
        _set_workers(c, _worker("primary"))
        return _caps()

    _stub_probe(monkeypatch, _finish_drain_then_answer)
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert "no longer exists" in r.json()["detail"]
    assert [w.id for w in state.subgen_workers.workers] == ["primary"]


# ── 24. probe_url: short timeout, client always closed ─────────────


@pytest.mark.asyncio
async def test_24_probe_url_uses_probe_timeout_and_closes(monkeypatch):
    from subarr import subgen_pool
    from subarr.routers import subgen_workers as rw

    seen = {}

    class _Client:
        def __init__(self, base_url=None):
            seen["base_url"] = base_url

        async def probe_capabilities(self, timeout=None):
            seen["timeout"] = timeout
            if seen.get("fail"):
                raise RuntimeError("boom")
            return "caps"

        async def aclose(self):
            seen["closed"] = seen.get("closed", 0) + 1

    monkeypatch.setattr(rw, "SubgenClient", _Client)
    assert await rw.probe_url("http://w9.test:9000") == "caps"
    assert seen["base_url"] == "http://w9.test:9000"
    assert seen["timeout"] is subgen_pool.PROBE_TIMEOUT
    assert seen["closed"] == 1
    seen["fail"] = True
    with pytest.raises(RuntimeError):
        await rw.probe_url("http://w9.test:9000")
    assert seen["closed"] == 2


# ── 25. Pins from the review's mutation sweep ──────────────────────


def test_25a_warning_hours_counts_whole_hours(app_with_stub, monkeypatch):
    from subarr.routers import subgen_workers as rw

    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2"))
    state.worker_health.record_probe("w2", _unreachable_caps("refused"), now_wall=_BASE_WALL)
    _hold(state.pending_queue, "TV/Show/held.mkv", "w2")
    monkeypatch.setattr(rw, "wall_now", lambda: _BASE_WALL + 30 * 3600 + 3599)
    warnings = c.get("/api/subgen/workers").json()["warnings"]
    assert warnings == [{"worker_id": "w2", "kind": "gone_with_held_jobs", "hours": 30}]


def test_25b_put_refuses_url_of_worker_being_removed(app_with_stub, monkeypatch):
    # w2 is dropped from the list but still has a job, so it stays in the pool
    # draining: a new worker on its URL would put two feeders on one queue.
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2", url="http://w2.test:9000"))
    _record_probe(state, "primary")
    _submit(state.pending_queue, "TV/Show/a.mkv", "w2")
    _forbid_probe(monkeypatch)
    body = {"workers": [_current_entry(c, "primary"), _new_entry("Again", "HTTP://W2.TEST:9000/")]}
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "this URL is already used by worker 'w2'"
    assert [w.id for w in state.subgen_workers.workers] == ["primary", "w2"]
    assert state.subgen_workers.get("w2").state == "active"


def test_25c_url_change_refused_when_worker_only_has_held_job(app_with_stub, monkeypatch):
    c = app_with_stub
    _quiesce(c)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2", url="http://w2.test:9000"))
    _record_probe(state, "primary")
    _hold(state.pending_queue, "TV/Show/held.mkv", "w2")
    _forbid_probe(monkeypatch)
    body = {"workers": [_current_entry(c, "primary"), _current_entry(c, "w2", url="http://w2-new.test:9000")]}
    r = c.put("/api/subgen/workers", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == "drain this worker before changing its URL"
    assert state.subgen_workers.get("w2").url == "http://w2.test:9000"


def test_25d_resume_paused_worker_allowed_while_primary_lacks_queue(app_with_stub, monkeypatch):
    # The /queue guard is about ENABLING an extra worker; a paused one is
    # already enabled, so resuming it is not refused.
    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2", state="paused"))
    _forbid_probe(monkeypatch)
    _record_probe(state, "primary", has_queue=False)
    r = c.post("/api/subgen/workers/w2/state", json={"state": "active"})
    assert r.status_code == 200, r.text
    assert state.subgen_workers.get("w2").state == "active"


def test_25e_replace_list_refuses_dropping_primary(app_with_stub, monkeypatch):
    from subarr import subgen_workers

    c = app_with_stub
    _quiesce(c)
    _patch_pool_clients(monkeypatch)
    state = c.app.state
    _set_workers(c, _worker("primary"), _worker("w2"))
    keep = (state.subgen_workers.get("w2"),)
    with pytest.raises(subgen_workers.WorkerConfigError, match="primary worker cannot be removed"):
        c.portal.call(state.worker_control.replace_list, keep)
    assert [w.id for w in state.subgen_workers.workers] == ["primary", "w2"]
