# #674 / #679: worker-aware readers of subgen's queue.
#
# Edge cases pinned here (one test per case):
# 1. single-worker GET /api/queue: exact golden response key set, no worker_id
#    on items, and the stub sees exactly one GET /queue per call.
# 2. two-worker GET /api/queue: primary processing 1 + queued 1, w2 queued 2
#    -> 4 items each tagged worker_id/worker_name, processing_count 1,
#    queued_count 3, no worker_errors key; other queue-body keys dropped.
# 3. GET /api/queue?worker_id=w2: only w2 items; ?worker_id=nope -> 404.
# 4. One worker unreadable: 200, worker_errors only for that worker, primary
#    items kept, no subgen_error; both unreadable -> subgen_error set too.
# 5. Per-worker path prefixes: w2 path_overrides {"": "/d"} keeps /d/TV/a.mkv
#    verbatim, drops /tmp/upload.wav on w2, keeps the primary's /media item.
# 6. Progress is primary-only: docker progress for a w2 path never merges into
#    the w2 item; recent_progress is not called when only w2 is processing.
# 7. History rows in multi carry worker_id/worker_name, a handed_off row also
#    carries handed_off_from_name, a removed worker shows its id as the name;
#    in single no row has those keys.
# 8. Cancel with no worker_id hits the primary only; path validation unchanged.
# 9. Cancel on w2 with queue_cancel False -> 503 built from w2's caps, no
#    request to either worker; with w2 queue_cancel True -> w2 only, result
#    passed through.
# 10. Cancel unknown worker -> 404 (multi and single); w2 transport error -> 502.
# 11. Single-worker cancel reads app.state.subgen_caps, not the pool's health
#     caps (queue_cancel False there still 503; True there succeeds).
# 12. _gpu_busy in multi: only w2 processing -> busy string; none processing ->
#     None; all workers unreadable -> None.
# 13. Dashboard stages scanning count sums workers; a w2-only processing item
#     gives top_meta containing "Second GPU" and no progress read.
# 14. Dashboard tiles present in multi (ok / error per health, disabled worker
#     "off") and absent in single.
# 15. Outage: primary unreachable (2 failed probes), w2 ok -> subgen_outage
#     None; both unreachable -> a dict.
# 16. Arena capacity gate routes to the selected worker (primary ineligible,
#     w2 free -> no wait and GET /queue went to w2 only); select_worker raising
#     SubgenUnavailable fails open after CAPACITY_PROBE_FAIL_OPEN_AFTER reads.
# 17. Pending list: multi -> held-for-w2 row shows held_for "Second GPU",
#     unassigned row held_for None; single -> no held_for key.
# 18. is_multi_pool: queue()-only object False, one-worker pool False,
#     two enabled workers True, multi() raising False.

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pool_helpers import make_pool

_SINGLE_QUEUE_BODY = {
    "processing": [{"path": "/media/TV/Show/a.mkv", "type": "transcribe"}],
    "queued": [{"path": "/media/TV/Show/b.mkv", "type": "transcribe"}],
    "processing_count": 1,
    "queued_count": 1,
    "idle": False,
    "version": "test",
}

_SINGLE_QUEUE_SEEN: list[httpx.Request] = []
_SINGLE_CANCEL_SEEN: list[httpx.Request] = []


def _single_queue_recording_handler(req: httpx.Request) -> httpx.Response:
    if req.method == "GET" and req.url.path == "/status":
        return httpx.Response(
            200,
            json={"version": "Subgen 2026.05.3, stable-ts 0.7.0, faster-whisper 1.0.3 (test)"},
        )
    if req.method == "GET" and req.url.path == "/queue":
        _SINGLE_QUEUE_SEEN.append(req)
        return httpx.Response(200, json=_SINGLE_QUEUE_BODY)
    return httpx.Response(404)


def _single_cancel_recording_handler(req: httpx.Request) -> httpx.Response:
    _SINGLE_CANCEL_SEEN.append(req)
    if req.method == "GET" and req.url.path == "/status":
        return httpx.Response(
            200,
            json={"version": "Subgen 2026.05.3, stable-ts 0.7.0, faster-whisper 1.0.3 (test)"},
        )
    if req.method == "POST" and req.url.path == "/queue/cancel":
        return httpx.Response(200, json={"cancelled": True, "path": req.url.params.get("path")})
    if req.method == "GET" and req.url.path == "/queue":
        return httpx.Response(200, json=dict(_SINGLE_QUEUE_BODY))
    return httpx.Response(404)


def _handler(queue_body=None, *, queue_status=200, cancel_handler=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(
                200,
                json={"version": "Subgen 2026.05.3, stable-ts 0.7.0, faster-whisper 1.0.3 (test)"},
            )
        if req.method == "GET" and req.url.path == "/queue":
            if queue_status != 200:
                return httpx.Response(queue_status, text="queue down")
            return httpx.Response(200, json=dict(queue_body or {}))
        if req.method == "POST" and req.url.path == "/queue/cancel":
            if cancel_handler is not None:
                return cancel_handler(req)
            return httpx.Response(200, json={"cancelled": True, "path": req.url.params.get("path")})
        return httpx.Response(404)

    return handler


def _raise_connect_error(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("w2 transport down")


def _worker(wid, name=None, **kw):
    from subarr.subgen_workers import Worker

    return Worker(wid, name or wid, f"http://{wid}.test:9000", **kw)


def _quiesce(client) -> None:
    """Stop the app's background pollers so request counts are deterministic."""
    state = client.app.state
    for name in ("watcher", "queue_feeder", "subgen_watchdog"):
        task = getattr(state, name, None)
        if task is not None and hasattr(task, "stop"):
            client.portal.call(task.stop)


def _install_pool(
    client,
    primary_handler,
    w2_handler=None,
    *,
    w2_state: str = "active",
    w2_overrides: dict | None = None,
    extra=(),
    eligible: bool = True,
):
    from subarr.subgen_workers import Worker

    _quiesce(client)
    specs = {
        "primary": (
            Worker("primary", "Primary GPU", "http://subgen.test:9000"),
            primary_handler,
        ),
        "w2": (
            Worker(
                "w2",
                "Second GPU",
                "http://w2.test:9000",
                state=w2_state,
                path_overrides=w2_overrides or {},
            ),
            w2_handler or _handler(),
        ),
    }
    specs.update({w.id: (w, h) for w, h in extra})
    pool, requests = make_pool(specs, eligible=eligible)
    client.app.state.subgen = pool
    return pool, requests


def _set_caps(pool, worker_id: str, **changes):
    from subarr.subgen_client import SubgenCapabilities

    caps = pool.caps(worker_id)
    if caps is None:
        caps = dataclasses.replace(
            SubgenCapabilities.unreachable(),
            reachable=True,
            has_queue=True,
            has_batch=True,
            version="v",
        )
    new_caps = dataclasses.replace(caps, **changes)
    pool.health.record_probe(worker_id, new_caps)
    return new_caps


def _close(client, pool) -> None:
    client.portal.call(pool.aclose)


def _item_tuples(items):
    return [(t["path"], t["worker_id"], t["worker_name"]) for t in items]


# ── 1: single-worker golden key set ──────────────────────────────────────


@pytest.mark.subgen(handler=_single_queue_recording_handler)
def test_01_single_worker_queue_golden_keys(app_with_stub):
    c = app_with_stub
    _quiesce(c)
    _SINGLE_QUEUE_SEEN.clear()

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {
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
    assert body["processing_count"] == 1
    assert body["queued_count"] == 1
    for item in body["processing"] + body["queued"]:
        assert "worker_id" not in item
        assert "worker_name" not in item
    assert len(_SINGLE_QUEUE_SEEN) == 1

    r2 = c.get("/api/queue")
    assert r2.status_code == 200
    assert len(_SINGLE_QUEUE_SEEN) == 2


# ── 2: two-worker merge ──────────────────────────────────────────────────


def test_02_two_workers_merge(app_with_stub):
    c = app_with_stub
    primary_body = {
        "processing": [{"path": "/media/TV/P1.mkv", "type": "transcribe"}],
        "queued": [{"path": "/media/TV/P2.mkv", "type": "transcribe"}],
        "processing_count": 1,
        "queued_count": 1,
        "idle": False,
        "version": "p-ver",
    }
    w2_body = {
        "processing": [],
        "queued": [
            {"path": "/media/TV/W1.mkv", "type": "transcribe"},
            {"path": "/media/TV/W2.mkv", "type": "transcribe"},
        ],
        "processing_count": 0,
        "queued_count": 2,
        "idle": True,
        "version": "w2-ver",
    }
    pool, _requests = _install_pool(c, _handler(primary_body), _handler(w2_body))

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert body["processing_count"] == 1
    assert body["queued_count"] == 3
    assert "worker_errors" not in body
    assert "subgen_error" not in body
    items = body["processing"] + body["queued"]
    assert len(items) == 4
    assert _item_tuples(body["processing"]) == [("/media/TV/P1.mkv", "primary", "Primary GPU")]
    assert _item_tuples(body["queued"]) == [
        ("/media/TV/P2.mkv", "primary", "Primary GPU"),
        ("/media/TV/W1.mkv", "w2", "Second GPU"),
        ("/media/TV/W2.mkv", "w2", "Second GPU"),
    ]
    # Other queue-body keys are not passed through in multi.
    assert "idle" not in body
    assert "version" not in body
    _close(c, pool)


# ── 3: ?worker_id filter and 404 ─────────────────────────────────────────


def test_03_worker_id_filter_and_unknown_404(app_with_stub):
    c = app_with_stub
    primary_body = {
        "processing": [{"path": "/media/TV/P1.mkv"}],
        "queued": [{"path": "/media/TV/P2.mkv"}],
    }
    w2_body = {
        "processing": [{"path": "/media/TV/W1.mkv"}],
        "queued": [{"path": "/media/TV/W2.mkv"}, {"path": "/media/TV/W3.mkv"}],
    }
    pool, _requests = _install_pool(c, _handler(primary_body), _handler(w2_body))

    r = c.get("/api/queue", params={"worker_id": "w2"})
    assert r.status_code == 200
    body = r.json()
    assert body["processing_count"] == 1
    assert body["queued_count"] == 2
    assert all(t["worker_id"] == "w2" for t in body["processing"] + body["queued"])
    assert _item_tuples(body["processing"]) == [("/media/TV/W1.mkv", "w2", "Second GPU")]
    assert _item_tuples(body["queued"]) == [
        ("/media/TV/W2.mkv", "w2", "Second GPU"),
        ("/media/TV/W3.mkv", "w2", "Second GPU"),
    ]

    r404 = c.get("/api/queue", params={"worker_id": "nope"})
    assert r404.status_code == 404
    _close(c, pool)


# ── 4: unreadable worker(s) ──────────────────────────────────────────────


def test_04_one_worker_unreadable(app_with_stub):
    c = app_with_stub
    primary_body = {
        "processing": [{"path": "/media/TV/P1.mkv"}],
        "queued": [{"path": "/media/TV/P2.mkv"}],
    }
    pool, _requests = _install_pool(c, _handler(primary_body), _handler(queue_status=500))

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert _item_tuples(body["processing"]) == [("/media/TV/P1.mkv", "primary", "Primary GPU")]
    assert _item_tuples(body["queued"]) == [("/media/TV/P2.mkv", "primary", "Primary GPU")]
    assert list(body["worker_errors"]) == ["w2"]
    assert "500" in body["worker_errors"]["w2"]
    assert "subgen_error" not in body
    _close(c, pool)


def test_04b_both_workers_unreadable_sets_subgen_error(app_with_stub):
    c = app_with_stub
    pool, _requests = _install_pool(c, _handler(queue_status=500), _handler(queue_status=500))

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert body["processing"] == []
    assert body["queued"] == []
    assert set(body["worker_errors"]) == {"primary", "w2"}
    assert body["subgen_error"] == body["worker_errors"]["primary"]
    _close(c, pool)


# ── 5: per-worker prefixes ───────────────────────────────────────────────


def test_05_per_worker_path_prefixes(app_with_stub):
    c = app_with_stub
    primary_body = {
        "processing": [],
        "queued": [
            {"path": "/media/TV/Primary.mkv"},
            {"path": "/tmp/upload.wav"},
        ],
    }
    w2_body = {
        "processing": [
            {"path": "/d/TV/a.mkv"},
            {"path": "/tmp/upload.wav"},
        ],
        "queued": [],
    }
    pool, _requests = _install_pool(
        c,
        _handler(primary_body),
        _handler(w2_body),
        w2_overrides={"": "/d"},
    )

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    # w2's path is kept verbatim (it is the cancel key for w2).
    assert _item_tuples(body["processing"]) == [("/d/TV/a.mkv", "w2", "Second GPU")]
    assert _item_tuples(body["queued"]) == [("/media/TV/Primary.mkv", "primary", "Primary GPU")]
    assert body["processing_count"] == 1
    assert body["queued_count"] == 1
    _close(c, pool)


# ── 6: progress is primary-only ──────────────────────────────────────────


def test_06_progress_only_primary_items(app_with_stub):
    c = app_with_stub
    primary_body = {
        "processing": [{"path": "/media/TV/Show/P.mkv"}],
        "queued": [],
    }
    w2_body = {
        "processing": [{"path": "/media/TV/Show/W.mkv"}],
        "queued": [],
    }
    pool, _requests = _install_pool(c, _handler(primary_body), _handler(w2_body))
    calls = []

    async def _spy(*a, **k):
        calls.append((a, k))
        return {"P.mkv": {"pct": 42, "eta": "1m"}, "W.mkv": {"pct": 77, "eta": "2m"}}

    c.app.state.docker.recent_progress = _spy

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    proc = {t["worker_id"]: t for t in body["processing"]}
    assert proc["primary"]["progress"]["pct"] == 42
    assert "progress" not in proc["w2"]
    assert len(calls) == 1
    _close(c, pool)


def test_06b_no_progress_read_when_only_w2_processes(app_with_stub):
    c = app_with_stub
    pool, _requests = _install_pool(
        c,
        _handler({"processing": [], "queued": []}),
        _handler({"processing": [{"path": "/media/TV/Show/W.mkv"}], "queued": []}),
    )
    calls = []

    async def _spy(*a, **k):
        calls.append((a, k))
        return {"W.mkv": {"pct": 77, "eta": "2m"}}

    c.app.state.docker.recent_progress = _spy

    r = c.get("/api/queue")
    assert r.status_code == 200
    body = r.json()
    assert len(body["processing"]) == 1
    assert body["processing"][0]["worker_id"] == "w2"
    assert "progress" not in body["processing"][0]
    assert calls == []
    _close(c, pool)


# ── 7: history rows are worker-aware ─────────────────────────────────────


def _seed_history_row(store, path: str, worker_id, status: str) -> None:
    from subarr import scan_store

    scan = store.create([path], reverse=False, worker_id=worker_id)
    scan.status = scan_store.SCAN_STATUS_DONE
    scan.results[0].status = status
    store.save(scan)


def test_07_history_rows_worker_aware_multi(app_with_stub):
    from subarr import scan_store

    c = app_with_stub
    pool, _requests = _install_pool(c, _handler(), _handler())
    store = c.app.state.scans
    _seed_history_row(store, "TV/Hist/primary.mkv", None, scan_store.PATH_STATUS_OK)
    _seed_history_row(store, "TV/Hist/w2.mkv", "w2", scan_store.PATH_STATUS_OK)
    _seed_history_row(store, "TV/Hist/handoff.mkv", "w2", scan_store.PATH_STATUS_HANDED_OFF)
    _seed_history_row(store, "TV/Hist/gone.mkv", "gone", scan_store.PATH_STATUS_OK)

    body = c.get("/api/queue").json()
    rows = {row["path"]: row for row in body["history"]}
    assert rows["TV/Hist/primary.mkv"]["worker_id"] == "primary"
    assert rows["TV/Hist/primary.mkv"]["worker_name"] == "Primary GPU"
    assert "handed_off_from_name" not in rows["TV/Hist/primary.mkv"]

    assert rows["TV/Hist/w2.mkv"]["worker_id"] == "w2"
    assert rows["TV/Hist/w2.mkv"]["worker_name"] == "Second GPU"

    assert rows["TV/Hist/handoff.mkv"]["worker_id"] == "w2"
    assert rows["TV/Hist/handoff.mkv"]["worker_name"] == "Second GPU"
    assert rows["TV/Hist/handoff.mkv"]["handed_off_from_name"] == "Second GPU"

    # A removed worker's row shows its id as the name.
    assert rows["TV/Hist/gone.mkv"]["worker_id"] == "gone"
    assert rows["TV/Hist/gone.mkv"]["worker_name"] == "gone"
    _close(c, pool)


def test_07b_history_rows_have_no_worker_keys_single(app_with_stub):
    from subarr import scan_store

    c = app_with_stub
    store = c.app.state.scans
    _seed_history_row(store, "TV/Hist/single.mkv", None, scan_store.PATH_STATUS_OK)
    _seed_history_row(store, "TV/Hist/single_handoff.mkv", None, scan_store.PATH_STATUS_HANDED_OFF)

    body = c.get("/api/queue").json()
    rows = {row["path"]: row for row in body["history"]}
    assert "TV/Hist/single.mkv" in rows
    for row in rows.values():
        assert "worker_id" not in row
        assert "worker_name" not in row
        assert "handed_off_from_name" not in row


# ── 8: cancel default primary ────────────────────────────────────────────


def test_08_cancel_defaults_to_primary(app_with_stub):
    c = app_with_stub
    pool, requests = _install_pool(
        c,
        _handler(
            cancel_handler=lambda req: httpx.Response(
                200, json={"cancelled": True, "path": req.url.params.get("path"), "by": "primary"}
            )
        ),
        _handler(
            cancel_handler=lambda req: httpx.Response(
                200, json={"cancelled": True, "path": req.url.params.get("path"), "by": "w2"}
            )
        ),
    )
    _set_caps(pool, "primary", queue_cancel=True)
    _set_caps(pool, "w2", queue_cancel=True)
    path = "/media/TV/Show/cancel-default.mkv"

    r = c.post("/api/queue/cancel", json={"path": path})
    assert r.status_code == 200
    assert r.json() == {"cancelled": True, "path": path, "by": "primary"}
    primary_cancels = [q for q in requests["primary"] if q.method == "POST" and q.url.path == "/queue/cancel"]
    w2_cancels = [q for q in requests["w2"] if q.method == "POST" and q.url.path == "/queue/cancel"]
    assert len(primary_cancels) == 1
    assert primary_cancels[0].url.params.get("path") == path
    assert w2_cancels == []

    # Path validation is unchanged and runs first.
    assert c.post("/api/queue/cancel", json={"path": "  "}).status_code == 400
    assert c.post("/api/queue/cancel", json={"path": "/media/../x.mkv"}).status_code == 400
    still_primary = [q for q in requests["primary"] if q.method == "POST" and q.url.path == "/queue/cancel"]
    assert len(still_primary) == 1
    _close(c, pool)


# ── 9: cancel named worker uses that worker's caps ───────────────────────


def test_09_cancel_named_worker_caps_gate(app_with_stub):
    c = app_with_stub
    pool, requests = _install_pool(
        c,
        _handler(),
        _handler(
            cancel_handler=lambda req: httpx.Response(
                200,
                json={
                    "cancelled": True,
                    "path": req.url.params.get("path"),
                    "reason": "already queued on w2",
                },
            )
        ),
    )
    _set_caps(pool, "primary", queue_cancel=True, subarr_subgen_patch_rev="PRIMARY-REV")
    _set_caps(pool, "w2", queue_cancel=False, subarr_subgen_patch_rev="W2-REV")
    path = "/media/TV/Show/cancel-w2.mkv"

    r = c.post("/api/queue/cancel", json={"path": path, "worker_id": "w2"})
    assert r.status_code == 503
    assert "W2-REV" in r.json()["detail"]
    assert "PRIMARY-REV" not in r.json()["detail"]
    for wid in ("primary", "w2"):
        assert [q for q in requests[wid] if q.url.path == "/queue/cancel"] == []

    _set_caps(pool, "w2", queue_cancel=True)
    r2 = c.post("/api/queue/cancel", json={"path": path, "worker_id": "w2"})
    assert r2.status_code == 200
    assert r2.json() == {"cancelled": True, "path": path, "reason": "already queued on w2"}
    primary_cancels = [q for q in requests["primary"] if q.url.path == "/queue/cancel"]
    w2_cancels = [q for q in requests["w2"] if q.url.path == "/queue/cancel"]
    assert primary_cancels == []
    assert len(w2_cancels) == 1
    assert w2_cancels[0].url.params.get("path") == path
    _close(c, pool)


# ── 10: cancel unknown worker / transport error ──────────────────────────


def test_10a_cancel_unknown_worker_404_multi(app_with_stub):
    c = app_with_stub
    pool, requests = _install_pool(c, _handler(), _handler())
    _set_caps(pool, "primary", queue_cancel=True)
    _set_caps(pool, "w2", queue_cancel=True)

    r = c.post("/api/queue/cancel", json={"path": "/media/TV/a.mkv", "worker_id": "nope"})
    assert r.status_code == 404
    assert r.json()["detail"] == "unknown worker"
    assert requests["primary"] == []
    assert requests["w2"] == []
    _close(c, pool)


def test_10b_cancel_unknown_worker_404_single(app_with_stub):
    c = app_with_stub
    for worker_id in ("w2", "nope"):
        r = c.post("/api/queue/cancel", json={"path": "/media/TV/a.mkv", "worker_id": worker_id})
        assert r.status_code == 404
        assert r.json()["detail"] == "unknown worker"


def test_10c_cancel_w2_transport_error_502(app_with_stub):
    c = app_with_stub
    pool, requests = _install_pool(
        c,
        _handler(),
        _handler(cancel_handler=_raise_connect_error),
    )
    _set_caps(pool, "primary", queue_cancel=True)
    _set_caps(pool, "w2", queue_cancel=True)

    r = c.post("/api/queue/cancel", json={"path": "/media/TV/a.mkv", "worker_id": "w2"})
    assert r.status_code == 502
    assert r.json()["detail"].startswith("subgen unavailable:")
    assert [q for q in requests["primary"] if q.url.path == "/queue/cancel"] == []
    _close(c, pool)


# ── 11: single-worker cancel reads app.state.subgen_caps ─────────────────


@pytest.mark.subgen(handler=_single_cancel_recording_handler)
def test_11_single_cancel_reads_subgen_caps(app_with_stub):
    import dataclasses as _dc

    c = app_with_stub
    _quiesce(c)
    _SINGLE_CANCEL_SEEN.clear()
    pool = c.app.state.subgen
    # The pool's own health caps say queue_cancel is available...
    _set_caps(pool, "primary", queue_cancel=True)
    # ...but the single-worker path must read app.state.subgen_caps.
    c.app.state.subgen_caps = _dc.replace(pool.caps("primary"), queue_cancel=False)

    path = "/media/TV/Show/single-cancel.mkv"
    r = c.post("/api/queue/cancel", json={"path": path})
    assert r.status_code == 503
    assert [q for q in _SINGLE_CANCEL_SEEN if q.url.path == "/queue/cancel"] == []

    c.app.state.subgen_caps = _dc.replace(pool.caps("primary"), queue_cancel=True)
    r2 = c.post("/api/queue/cancel", json={"path": path})
    assert r2.status_code == 200
    cancels = [q for q in _SINGLE_CANCEL_SEEN if q.url.path == "/queue/cancel"]
    assert len(cancels) == 1
    assert cancels[0].url.params.get("path") == path


# ── 12: enrichment GPU gate (_gpu_busy) ──────────────────────────────────


def _fake_request(pool):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(subgen=pool)))


@pytest.mark.asyncio
async def test_12a_gpu_busy_only_w2_processing(subarr_env):
    from subarr.routers import enrichment

    pool, _requests = make_pool(
        {
            "primary": (
                _worker("primary", "Primary GPU"),
                _handler({"processing": [], "queued": [], "processing_count": 0}),
            ),
            "w2": (
                _worker("w2", "Second GPU"),
                _handler(
                    {
                        "processing": [
                            {"path": "/media/TV/w2a.mkv"},
                            {"path": "/media/TV/w2b.mkv"},
                        ],
                        "queued": [],
                        "processing_count": 2,
                    }
                ),
            ),
        }
    )
    try:
        got = await enrichment._gpu_busy(_fake_request(pool))
        assert got == "subgen busy: 2 transcribing (/media/TV/w2a.mkv)"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_12b_gpu_busy_nothing_processing(subarr_env):
    from subarr.routers import enrichment

    pool, _requests = make_pool(
        {
            "primary": (
                _worker("primary", "Primary GPU"),
                _handler({"processing": [], "queued": [], "processing_count": 0}),
            ),
            "w2": (
                _worker("w2", "Second GPU"),
                _handler({"processing": [], "queued": [], "processing_count": 0}),
            ),
        }
    )
    try:
        assert await enrichment._gpu_busy(_fake_request(pool)) is None
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_12c_gpu_busy_all_unreadable(subarr_env):
    from subarr.routers import enrichment

    pool, _requests = make_pool(
        {
            "primary": (_worker("primary", "Primary GPU"), _handler(queue_status=500)),
            "w2": (_worker("w2", "Second GPU"), _handler(queue_status=500)),
        }
    )
    try:
        assert await enrichment._gpu_busy(_fake_request(pool)) is None
    finally:
        await pool.aclose()


# ── 13: dashboard stages scanning sums workers ───────────────────────────


def test_13_dashboard_stages_sum_workers_and_w2_top_meta(no_dashboard_warm, app_with_stub):
    c = app_with_stub
    c.app.state.subgen_caps = dataclasses.replace(c.app.state.subgen_caps, reachable=True, has_queue=True)
    primary_body = {
        "processing": [],
        "queued": [
            {"path": "/media/TV/Q1.mkv"},
            {"path": "/media/TV/Q2.mkv"},
        ],
    }
    w2_body = {
        "processing": [{"path": "/media/TV/W.mkv"}],
        "queued": [{"path": "/media/TV/WQ.mkv"}],
    }
    pool, _requests = _install_pool(c, _handler(primary_body), _handler(w2_body))
    calls = []

    async def _spy(*a, **k):
        calls.append((a, k))
        return {"W.mkv": {"pct": 55, "eta": "1m"}}

    c.app.state.docker.recent_progress = _spy

    r = c.get("/api/home/dashboard?fresh=true")
    assert r.status_code == 200
    payload = r.json()
    scanning = next(s for s in payload["stages"] if s["id"] == "scanning")
    assert scanning["active"] == 1
    assert scanning["queued"] == 3
    assert scanning["count"] == 4
    assert scanning["top"] == "/media/TV/W.mkv"
    assert "Second GPU" in scanning["topMeta"]
    assert scanning["live"] is True
    assert scanning["progress"] is None
    assert calls == []
    _close(c, pool)


# ── 14: dashboard worker tiles ───────────────────────────────────────────


def test_14a_dashboard_worker_tiles_multi(no_dashboard_warm, app_with_stub):
    from subarr.subgen_client import SubgenCapabilities

    c = app_with_stub
    pool, _requests = _install_pool(
        c,
        _handler(),
        _handler(),
        eligible=False,
        extra=[
            (
                _worker("third", "Third GPU", state="disabled"),
                _handler(),
            )
        ],
    )
    pool.health.record_probe(
        "primary",
        dataclasses.replace(
            SubgenCapabilities.unreachable(),
            reachable=True,
            has_queue=True,
            version="p-ver",
            is_subarr_subgen=True,
        ),
    )
    pool.health.record_probe("w2", SubgenCapabilities.unreachable("transport"))

    payload = c.get("/api/home/dashboard?fresh=true").json()
    tiles = payload["subgen_worker_tiles"]
    assert [t["id"] for t in tiles] == ["primary", "w2", "third"]
    for tile in tiles:
        assert set(tile) == {"id", "name", "status", "version", "extra", "offline_since"}

    primary, w2, third = tiles
    assert primary["name"] == "Primary GPU"
    assert primary["status"] == "ok"
    assert primary["version"] == "p-ver"
    assert primary["extra"] == "subarr-subgen"
    assert primary["offline_since"] is None

    assert w2["name"] == "Second GPU"
    assert w2["status"] == "error"
    assert w2["version"] == "?"
    assert w2["extra"].startswith("unreachable for ")
    assert "(transport)" in w2["extra"]
    assert w2["offline_since"] is not None

    assert third["name"] == "Third GPU"
    assert third["status"] == "off"
    assert third["version"] == "?"
    assert third["extra"] == "disabled"
    assert third["offline_since"] is None
    _close(c, pool)


def test_14b_dashboard_no_worker_tiles_single(no_dashboard_warm, app_with_stub):
    c = app_with_stub
    payload = c.get("/api/home/dashboard?fresh=true").json()
    assert "subgen_worker_tiles" not in payload
    assert "subgen_outage" in payload


# ── 15: outage block uses all workers ────────────────────────────────────


def test_15_outage_requires_every_worker_unreachable(no_dashboard_warm, app_with_stub):
    from subarr.subgen_client import SubgenCapabilities

    c = app_with_stub
    pool, _requests = _install_pool(c, _handler(), _handler())
    fail = SubgenCapabilities.unreachable("transport")
    pool.health.record_probe("primary", fail)
    pool.health.record_probe("primary", fail)

    payload = c.get("/api/home/dashboard?fresh=true").json()
    assert payload["subgen_outage"] is None

    pool.health.record_probe("w2", fail)
    pool.health.record_probe("w2", fail)
    payload2 = c.get("/api/home/dashboard?fresh=true").json()
    assert isinstance(payload2["subgen_outage"], dict)
    _close(c, pool)


# ── 16: arena capacity gate ──────────────────────────────────────────────


class _NoopRunner:
    async def preflight(self): ...

    async def prepare(self, p):
        return []

    async def cleanup(self): ...


def _arena_store(tmp_path):
    import subarr
    from subarr.arena_store import ArenaStore

    migrations = Path(subarr.__file__).parent / "migrations"
    store = ArenaStore(tmp_path / "arena.db")
    store._conn.executescript((migrations / "009_arena_runs.sql").read_text())
    store._conn.executescript((migrations / "023_arena_cps_thresholds.sql").read_text())
    return store


@pytest.mark.asyncio
async def test_16a_arena_capacity_gate_routes_to_selected_worker(tmp_path, subarr_env):
    from subarr.arena import ConfigVariant
    from subarr.arena_service import ArenaService
    from subarr.subgen_client import SubgenCapabilities

    busy_primary = {
        "processing": [{"path": f"/m/{i}.mkv"} for i in range(5)],
        "queued": [],
        "processing_count": 5,
    }
    free_w2 = {"processing": [], "queued": [], "processing_count": 0}
    pool, requests = make_pool(
        {
            "primary": (_worker("primary", "Primary GPU"), _handler(busy_primary)),
            "w2": (_worker("w2", "Second GPU"), _handler(free_w2)),
        },
        eligible=False,
    )
    try:
        pool.health.record_probe("primary", SubgenCapabilities.unreachable("transport"))
        pool.health.record_probe(
            "w2",
            dataclasses.replace(
                SubgenCapabilities.unreachable(),
                reachable=True,
                has_queue=True,
                has_batch=True,
                version="v",
                concurrent_transcriptions=1,
            ),
        )
        assert pool.select_worker().id == "w2"

        svc = ArenaService(
            _arena_store(tmp_path),
            build_runner=lambda run: _NoopRunner(),
            subgen_provider=lambda: pool,
            caps_provider=lambda: SimpleNamespace(concurrent_transcriptions=1),
            capacity_poll_interval_s=0.01,
        )
        run = svc.create("/m.mkv", [ConfigVariant("a", {})])
        await asyncio.wait_for(svc._await_capacity(run), timeout=2)

        primary_queues = [q for q in requests["primary"] if q.method == "GET" and q.url.path == "/queue"]
        w2_queues = [q for q in requests["w2"] if q.method == "GET" and q.url.path == "/queue"]
        assert primary_queues == []
        assert len(w2_queues) == 1
        assert run.status != "waiting_for_capacity"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_16c_arena_capacity_gate_uses_routed_workers_n(tmp_path, subarr_env):
    """The combined caps say 5 slots, the routed worker has 1 and it is busy:
    the gate must wait on the routed worker's own N."""
    from subarr.arena import ConfigVariant
    from subarr.arena_service import ArenaService
    from subarr.subgen_client import SubgenCapabilities

    busy_w2 = {"processing": [{"path": "/m/w2.mkv"}], "queued": [], "processing_count": 1}
    pool, _requests = make_pool(
        {
            "primary": (_worker("primary", "Primary GPU"), _handler({"processing": [], "queued": []})),
            "w2": (_worker("w2", "Second GPU"), _handler(busy_w2)),
        },
        eligible=False,
    )
    try:
        pool.health.record_probe("primary", SubgenCapabilities.unreachable("transport"))
        pool.health.record_probe(
            "w2",
            dataclasses.replace(
                SubgenCapabilities.unreachable(),
                reachable=True,
                has_queue=True,
                has_batch=True,
                version="v",
                concurrent_transcriptions=1,
            ),
        )
        assert pool.select_worker().id == "w2"

        svc = ArenaService(
            _arena_store(tmp_path),
            build_runner=lambda run: _NoopRunner(),
            subgen_provider=lambda: pool,
            caps_provider=lambda: SimpleNamespace(concurrent_transcriptions=5),
            capacity_poll_interval_s=0.01,
        )
        run = svc.create("/m.mkv", [ConfigVariant("a", {})])
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(svc._await_capacity(run), timeout=0.3)
        assert run.status == "waiting_for_capacity"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_16b_arena_capacity_gate_select_worker_fail_open(tmp_path, subarr_env):
    from subarr.arena import ConfigVariant
    from subarr.arena_service import CAPACITY_PROBE_FAIL_OPEN_AFTER, ArenaService

    pool, requests = make_pool(
        {
            "primary": (_worker("primary", "Primary GPU"), _handler({"processing": [], "queued": []})),
            "w2": (_worker("w2", "Second GPU"), _handler({"processing": [], "queued": []})),
        },
        eligible=False,
    )
    try:
        calls = []
        original = pool.select_worker

        def counting(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)

        pool.select_worker = counting

        svc = ArenaService(
            _arena_store(tmp_path),
            build_runner=lambda run: _NoopRunner(),
            subgen_provider=lambda: pool,
            caps_provider=lambda: SimpleNamespace(concurrent_transcriptions=1),
            capacity_poll_interval_s=0.001,
        )
        run = svc.create("/m.mkv", [ConfigVariant("a", {})])
        await asyncio.wait_for(svc._await_capacity(run), timeout=2)

        assert len(calls) == CAPACITY_PROBE_FAIL_OPEN_AFTER
        assert requests["primary"] == []
        assert requests["w2"] == []
        assert run.status != "waiting_for_capacity"
    finally:
        await pool.aclose()


# ── 17: pending list held_for ────────────────────────────────────────────


def test_17a_pending_held_for_multi(app_with_stub):
    c = app_with_stub
    pool, _requests = _install_pool(c, _handler(), _handler())
    store = c.app.state.pending_queue
    held = store.enqueue("TV/Show/held.mkv", source="gaps")
    store.enqueue("TV/Show/free.mkv", source="gaps")
    store._conn.execute("UPDATE pending_queue SET worker_id = ? WHERE id = ?", ("w2", held.id))

    r = c.get("/api/queue/pending")
    assert r.status_code == 200
    rows = {row["canonical_path"]: row for row in r.json()["pending"]}
    assert rows["TV/Show/held.mkv"]["held_for"] == "Second GPU"
    assert rows["TV/Show/free.mkv"]["held_for"] is None
    _close(c, pool)


def test_17c_pending_held_for_removed_worker_shows_id(app_with_stub):
    c = app_with_stub
    pool, _requests = _install_pool(c, _handler(), _handler())
    store = c.app.state.pending_queue
    held = store.enqueue("TV/Show/orphan.mkv", source="gaps")
    store._conn.execute("UPDATE pending_queue SET worker_id = ? WHERE id = ?", ("gone", held.id))

    r = c.get("/api/queue/pending")
    assert r.status_code == 200
    rows = {row["canonical_path"]: row for row in r.json()["pending"]}
    assert rows["TV/Show/orphan.mkv"]["held_for"] == "gone"
    _close(c, pool)


def test_17b_pending_no_held_for_single(app_with_stub):
    c = app_with_stub
    _quiesce(c)
    c.app.state.pending_queue.enqueue("TV/Show/one.mkv", source="gaps")
    r = c.get("/api/queue/pending")
    assert r.status_code == 200
    rows = r.json()["pending"]
    assert [row["canonical_path"] for row in rows] == ["TV/Show/one.mkv"]
    assert "held_for" not in rows[0]


# ── 18: is_multi_pool shapes ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_18_is_multi_pool_shapes(subarr_env):
    from subarr import subgen_pool

    class OnlyQueue:
        async def queue(self):
            return {}

    class BrokenMulti:
        def multi(self):
            raise RuntimeError("boom")

        def queue_all(self):
            return []

    class MissingQueueAll:
        def multi(self):
            return True

    assert subgen_pool.is_multi_pool(OnlyQueue()) is False
    assert subgen_pool.is_multi_pool(None) is False
    assert subgen_pool.is_multi_pool(BrokenMulti()) is False
    assert subgen_pool.is_multi_pool(MissingQueueAll()) is False

    single_pool, _r1 = make_pool(
        {"primary": (_worker("primary", "Primary GPU"), _handler())},
    )
    two_pool, _r2 = make_pool(
        {
            "primary": (_worker("primary", "Primary GPU"), _handler()),
            "w2": (_worker("w2", "Second GPU"), _handler()),
        }
    )
    try:
        assert single_pool.multi() is False
        assert subgen_pool.is_multi_pool(single_pool) is False
        assert two_pool.multi() is True
        assert subgen_pool.is_multi_pool(two_pool) is True
    finally:
        await single_pool.aclose()
        await two_pool.aclose()
