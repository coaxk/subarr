"""SubgenPool queue, batch, queue_all and probe methods (#674, #679)."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from pathlib import Path

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr import subgen_client
from subarr.migrate import run_migrations
from subarr.subgen_generations import GenerationStore
from subarr.subgen_health import WorkerHealthBook
from subarr.subgen_pool import WorkerQueue
from subarr.subgen_workers import Worker


@pytest.fixture
def generations(tmp_path: Path):
    db = tmp_path / "g.db"
    run_migrations(db)
    store = GenerationStore(db)
    yield store
    store.close()


def _ok_caps(**kw):
    return dataclasses.replace(
        subgen_client.SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version="v",
        **kw,
    )


def _worker(wid: str, level: int = 1, state: str = "active") -> Worker:
    return Worker(wid, wid, f"http://{wid}:9000", level=level, state=state)


def _batch_handler(body: dict):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/batch":
            return httpx.Response(200, json=body)
        return base(req)

    return handler


def _queue_handler(queue: dict):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(200, json=queue)
        return ok_handler()(req)

    return handler


def _api_handler(capabilities: dict | None = None):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(200, json={"version": "Subgen 2026.12.4, stable-ts 0.7"})
        if req.method == "GET" and req.url.path == "/queue":
            body: dict = {"queued": [], "processing": []}
            if capabilities is not None:
                body["capabilities"] = capabilities
            return httpx.Response(200, json=body)
        return base(req)

    return handler


@pytest.mark.asyncio
async def test_queue_none_targets_primary_not_lowest_level():
    primary = _worker("primary", level=2)
    w2 = _worker("w2", level=1)
    body = {"queued": [], "processing": [], "from": "primary"}
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler(body)),
            "w2": (w2, _queue_handler({"queued": [], "processing": [], "from": "w2"})),
        }
    )
    assert await pool.queue() == body
    assert [r.url.path for r in requests["primary"]] == ["/queue"]
    assert requests["w2"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_worker_id_targets_that_worker():
    primary = _worker("primary", level=2)
    w2 = _worker("w2", level=1)
    w2_body = {"queued": [], "processing": [], "from": "w2"}
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": [], "from": "primary"})),
            "w2": (w2, _queue_handler(w2_body)),
        }
    )
    assert await pool.queue(worker_id="w2") == w2_body
    assert requests["primary"] == []
    assert [r.url.path for r in requests["w2"]] == ["/queue"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_unknown_worker_raises_keyerror():
    primary = _worker("primary")
    pool, requests = make_pool({"primary": (primary, ok_handler())})
    with pytest.raises(KeyError):
        await pool.queue(worker_id="nope")
    assert requests["primary"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_cancel_two_workers_targets_named_worker():
    primary = _worker("primary", level=2)
    w2 = _worker("w2", level=1)
    base = ok_handler()

    def cancel_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/queue/cancel":
            return httpx.Response(200, json={"cancelled": True})
        return base(req)

    pool, requests = make_pool({"primary": (primary, cancel_handler), "w2": (w2, cancel_handler)})
    assert await pool.queue_cancel("/media/TV/a.mkv", worker_id="w2") == {"cancelled": True}
    assert requests["primary"] == []
    assert len(requests["w2"]) == 1
    req = requests["w2"][0]
    assert req.method == "POST"
    assert req.url.path == "/queue/cancel"
    assert req.url.params["path"] == "/media/TV/a.mkv"
    await pool.aclose()


@pytest.mark.asyncio
async def test_batch_forwards_kwargs_to_named_worker():
    primary = _worker("primary", level=2)
    w2 = _worker("w2", level=1)
    body = {"walked": 1, "queued": 1}
    pool, requests = make_pool(
        {
            "primary": (primary, _batch_handler({"walked": 0, "queued": 0})),
            "w2": (w2, _batch_handler(body)),
        }
    )
    result = await pool.batch(
        "/d/TV",
        worker_id="w2",
        reverse=False,
        task="translate",
        ignore_forced=True,
        bypass_skip=True,
    )
    assert result == (200, body)
    assert requests["primary"] == []
    assert len(requests["w2"]) == 1
    req = requests["w2"][0]
    assert req.method == "POST"
    assert req.url.path == "/batch"
    assert dict(req.url.params) == {
        "directory": "/d/TV",
        "reverse": "false",
        "task": "translate",
        "ignore_forced": "true",
        "bypass_skip": "true",
    }
    await pool.aclose()


@pytest.mark.asyncio
async def test_batch_default_targets_primary():
    primary = _worker("primary", level=2)
    w2 = _worker("w2", level=1)
    body = {"walked": 1, "queued": 1}
    pool, requests = make_pool(
        {
            "primary": (primary, _batch_handler(body)),
            "w2": (w2, _batch_handler({"walked": 0, "queued": 0})),
        }
    )
    assert await pool.batch("/media/TV") == (200, body)
    assert [r.url.path for r in requests["primary"]] == ["/batch"]
    assert dict(requests["primary"][0].url.params)["directory"] == "/media/TV"
    assert requests["w2"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_returns_every_enabled_worker_with_error_entry():
    primary = _worker("primary")
    w2 = _worker("w2")
    primary_body = {"queued": [], "processing": [], "ok": True}

    def fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=req)

    pool, requests = make_pool({"primary": (primary, _queue_handler(primary_body)), "w2": (w2, fail)})
    results = await pool.queue_all()
    assert [entry.worker_id for entry in results] == ["primary", "w2"]
    assert results[0] == WorkerQueue("primary", primary_body, None)
    assert results[1].worker_id == "w2"
    assert results[1].queue is None
    assert isinstance(results[1].error, str) and results[1].error
    assert requests["primary"] != []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_excludes_disabled_worker():
    primary = _worker("primary")
    w2 = _worker("w2")
    w3 = _worker("w3", state="disabled")
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, _queue_handler({"queued": [], "processing": []})),
            "w3": (w3, ok_handler()),
        }
    )
    results = await pool.queue_all()
    assert [entry.worker_id for entry in results] == ["primary", "w2"]
    assert requests["w3"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_skip_unreachable_makes_no_request_and_no_bump(generations):
    health = WorkerHealthBook()
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, _queue_handler({"queued": [], "processing": []})),
        },
        health=health,
        eligible=False,
        generations=generations,
    )
    for _ in range(2):
        health.record_probe("w2", subgen_client.SubgenCapabilities.unreachable())
    results = await pool.queue_all(skip_unreachable=True)
    assert results[1] == WorkerQueue("w2", None, "marked unreachable")
    assert requests["w2"] == []
    assert generations.get("w2") == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_skip_unreachable_with_one_failure_makes_request():
    health = WorkerHealthBook()
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, _queue_handler({"queued": [], "processing": [], "ok": 2})),
        },
        health=health,
        eligible=False,
    )
    health.record_probe("w2", subgen_client.SubgenCapabilities.unreachable())
    results = await pool.queue_all(skip_unreachable=True)
    assert results[1] == WorkerQueue("w2", {"queued": [], "processing": [], "ok": 2}, None)
    assert len(requests["w2"]) == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_is_concurrent():
    primary = _worker("primary")
    w2 = _worker("w2")

    async def slow(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={"queued": [], "processing": []})

    pool, _requests = make_pool({"primary": (primary, slow), "w2": (w2, slow)})
    started = time.monotonic()
    results = await pool.queue_all()
    elapsed = time.monotonic() - started
    assert [entry.worker_id for entry in results] == ["primary", "w2"]
    assert all(entry.error is None for entry in results)
    assert elapsed < 0.55
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_uses_short_timeout_only_when_multi():
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, _queue_handler({"queued": [], "processing": []})),
        }
    )
    await pool.queue_all()
    for worker_id in ("primary", "w2"):
        assert [r.url.path for r in requests[worker_id]] == ["/queue"]
        assert requests[worker_id][0].extensions["timeout"]["read"] == 10.0
    await pool.aclose()

    only = _worker("primary")
    pool1, requests1 = make_pool({"primary": (only, _queue_handler({"queued": [], "processing": []}))})
    await pool1.queue_all()
    assert requests1["primary"][0].extensions["timeout"]["read"] == 120.0
    await pool1.aclose()


@pytest.mark.asyncio
async def test_failed_queue_all_read_bumps_generation_and_success_leaves_zero(tmp_path, generations):
    primary = _worker("primary")
    w2 = _worker("w2")

    def fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=req)

    pool, _requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, fail),
        },
        generations=generations,
    )
    await pool.queue_all()
    assert generations.get("w2") == 1
    assert generations.get("primary") == 0
    await pool.aclose()

    db2 = tmp_path / "ok.db"
    run_migrations(db2)
    store2 = GenerationStore(db2)
    try:
        pool2, _ = make_pool(
            {
                "primary": (primary, _queue_handler({"queued": [], "processing": []})),
                "w2": (w2, _queue_handler({"queued": [], "processing": []})),
            },
            generations=store2,
        )
        await pool2.queue_all()
        assert store2.get("primary") == 0
        assert store2.get("w2") == 0
        await pool2.aclose()
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_queue_named_worker_failure_raises_and_bumps_generation(generations):
    primary = _worker("primary")
    w2 = _worker("w2")

    def fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=req)

    pool, _requests = make_pool(
        {"primary": (primary, ok_handler()), "w2": (w2, fail)},
        generations=generations,
    )
    with pytest.raises(subgen_client.SubgenUnavailable):
        await pool.queue(worker_id="w2")
    assert generations.get("w2") == 1
    assert generations.get("primary") == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_success_records_health_and_persists_caps(generations):
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, _requests = make_pool(
        {"primary": (primary, ok_handler()), "w2": (w2, ok_handler())},
        eligible=False,
        generations=generations,
    )
    caps = await pool.probe_worker("w2")
    assert caps.reachable is True
    assert pool.health.get("w2").caps is caps
    assert pool.health.get("w2").last_probe_ok is True
    assert generations.load_caps("w2") is not None
    assert generations.get("w2") == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_failure_records_health_and_bumps_generation(generations):
    primary = _worker("primary")
    w2 = _worker("w2")
    base = ok_handler()

    def failing(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(500, text="nope")
        return base(req)

    pool, _requests = make_pool(
        {"primary": (primary, ok_handler()), "w2": (w2, failing)},
        eligible=False,
        generations=generations,
    )
    caps = await pool.probe_worker("w2")
    assert caps.reachable is False
    assert pool.health.get("w2").last_probe_ok is False
    assert generations.get("w2") == 1
    assert generations.load_caps("w2") is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_capabilities_combines_differing_feature_flags():
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, _requests = make_pool(
        {
            "primary": (primary, _api_handler({"queue_cancel": True, "per_request_task": True})),
            "w2": (w2, _api_handler()),
        },
        eligible=False,
    )
    combined = await pool.probe_capabilities()
    assert pool.caps("primary").queue_cancel is True
    assert pool.caps("w2").queue_cancel is False
    assert combined.reachable is True
    assert combined.is_subarr_subgen is True
    assert combined.queue_cancel is False
    assert combined.per_request_task is False
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_capabilities_uses_probe_timeout_only_when_multi():
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, requests = make_pool(
        {"primary": (primary, ok_handler()), "w2": (w2, ok_handler())},
        eligible=False,
    )
    await pool.probe_capabilities()
    for worker_id in ("primary", "w2"):
        assert [r.url.path for r in requests[worker_id]] == ["/status", "/queue"]
        assert all(r.extensions["timeout"]["read"] == 10.0 for r in requests[worker_id])
    await pool.aclose()

    only = _worker("primary")
    pool1, requests1 = make_pool({"primary": (only, ok_handler())}, eligible=False)
    await pool1.probe_capabilities()
    assert [r.url.path for r in requests1["primary"]] == ["/status", "/queue"]
    assert all(r.extensions["timeout"]["read"] == 120.0 for r in requests1["primary"])
    await pool1.aclose()


def test_combined_caps_single_enabled_worker_is_that_workers_object():
    primary = _worker("primary")
    w2 = _worker("w2", state="disabled")
    pool, _requests = make_pool({"primary": (primary, ok_handler()), "w2": (w2, ok_handler())})
    caps = pool.health.get("primary").caps
    assert pool.combined_caps() is caps


@pytest.mark.asyncio
async def test_probe_capabilities_zero_enabled_returns_unreachable_without_requests():
    w1 = _worker("primary", state="disabled")
    w2 = _worker("w2", state="disabled")
    pool, requests = make_pool({"primary": (w1, ok_handler()), "w2": (w2, ok_handler())}, eligible=False)
    result = await pool.probe_capabilities()
    assert result.reachable is False
    assert isinstance(result, subgen_client.SubgenCapabilities)
    assert requests["primary"] == [] and requests["w2"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_default_reads_even_a_worker_marked_unreachable():
    # skip_unreachable defaults to False: every enabled worker is asked.
    health = WorkerHealthBook()
    primary = _worker("primary")
    w2 = _worker("w2")
    pool, requests = make_pool(
        {
            "primary": (primary, _queue_handler({"queued": [], "processing": []})),
            "w2": (w2, _queue_handler({"queued": [], "processing": []})),
        },
        health=health,
        eligible=False,
    )
    for _ in range(2):
        health.record_probe("w2", subgen_client.SubgenCapabilities.unreachable())
    results = await pool.queue_all()
    assert results[1] == WorkerQueue("w2", {"queued": [], "processing": []}, None)
    assert len(requests["w2"]) == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_all_error_text_is_message_else_type_name():
    def boom_with_text(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused by w2")

    def boom_blank(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("")

    primary = _worker("primary")
    w2 = _worker("w2")
    pool, _ = make_pool({"primary": (primary, boom_blank), "w2": (w2, boom_with_text)})
    results = await pool.queue_all()
    # SubgenClient wraps the transport error; its message names the cause.
    assert results[1].error and "refused by w2" in results[1].error
    await pool.aclose()

    class _Blank(Exception):
        def __str__(self) -> str:
            return ""

    async def raise_blank(*args, **kwargs):
        raise _Blank()

    pool, _ = make_pool({"primary": (primary, ok_handler()), "w2": (w2, ok_handler())})
    pool.client("w2").queue = raise_blank
    results = await pool.queue_all()
    assert results[1].error == "_Blank"
    assert results[0].error is None
    await pool.aclose()
