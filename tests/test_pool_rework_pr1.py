"""Review-rework tests for the multi-worker subgen pool (#674, #679)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr import subgen_client
from subarr.migrate import run_migrations
from subarr.pending_queue import PendingQueueStore
from subarr.subgen_caps import combine_caps
from subarr.subgen_generations import GenerationStore
from subarr.subgen_health import WorkerHealthBook
from subarr.subgen_pool import WorkerQueue
from subarr.subgen_workers import Worker


def _worker(wid: str, level: int = 1, state: str = "active", **kw) -> Worker:
    return Worker(wid, wid, f"http://{wid}:9000", level=level, state=state, **kw)


def _ok_caps(**kw):
    kw.setdefault("version", "v")
    return dataclasses.replace(
        subgen_client.SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        **kw,
    )


class _FakeGenerationStore:
    """Fake store whose bump/save_caps can be made to raise."""

    def __init__(self, *, bump_raises: bool = False, save_raises_times: int = 0):
        self.bump_raises = bump_raises
        self.save_raises_times = save_raises_times
        self.bumps: list[str] = []
        self.saves: list[tuple[str, str]] = []

    def bump(self, worker_id: str) -> int:
        if self.bump_raises:
            raise sqlite3.OperationalError("database is locked")
        self.bumps.append(worker_id)
        return len(self.bumps)

    def save_caps(self, worker_id: str, caps_json: str) -> None:
        if self.save_raises_times > 0:
            self.save_raises_times -= 1
            raise sqlite3.OperationalError("database is locked")
        self.saves.append((worker_id, caps_json))

    def get(self, worker_id: str) -> int:
        return 0


class _CountingStore:
    def __init__(self, inner: GenerationStore):
        self._inner = inner
        self.save_calls: list[tuple[str, str]] = []

    def bump(self, worker_id: str) -> int:
        return self._inner.bump(worker_id)

    def save_caps(self, worker_id: str, caps_json: str) -> None:
        self.save_calls.append((worker_id, caps_json))
        self._inner.save_caps(worker_id, caps_json)

    def get(self, worker_id: str) -> int:
        return self._inner.get(worker_id)


def _failing_connect_handler(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("boom", request=req)


@pytest.mark.asyncio
async def test_queue_failing_store_still_raises_original_unavailable(caplog):
    primary = _worker("primary")
    store = _FakeGenerationStore(bump_raises=True)
    pool, _requests = make_pool(
        {"primary": (primary, _failing_connect_handler)},
        eligible=False,
        generations=store,
    )
    with (
        caplog.at_level(logging.WARNING, logger="subarr.subgen_pool"),
        pytest.raises(subgen_client.SubgenUnavailable),
    ):
        await pool.queue()
    assert any("generation store write failed" in rec.message for rec in caplog.records)
    assert store.bumps == []

    sentinel = subgen_client.SubgenUnavailable("original")

    async def raise_sentinel(*args, **kwargs):
        raise sentinel

    pool.client("primary").queue = raise_sentinel
    with pytest.raises(subgen_client.SubgenUnavailable) as exc_info:
        await pool.queue()
    assert exc_info.value is sentinel
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_with_real_locked_generation_store_still_raises_unavailable(tmp_path, caplog):
    db = tmp_path / "g.db"
    run_migrations(db)
    store = GenerationStore(db)
    blocker = sqlite3.connect(str(db), isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        primary = _worker("primary")
        pool, _requests = make_pool(
            {"primary": (primary, _failing_connect_handler)},
            eligible=False,
            generations=store,
        )
        started = time.monotonic()
        with (
            caplog.at_level(logging.WARNING, logger="subarr.subgen_pool"),
            pytest.raises(subgen_client.SubgenUnavailable),
        ):
            await pool.queue()
        elapsed = time.monotonic() - started
        assert elapsed < 6.0
        assert "generation store write failed" in caplog.text
        await pool.aclose()
    finally:
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
        store.close()


@pytest.mark.asyncio
async def test_queue_all_failing_worker_with_raising_store_still_never_raises():
    primary = _worker("primary")
    w2 = _worker("w2")
    store = _FakeGenerationStore(bump_raises=True)
    pool, _requests = make_pool(
        {
            "primary": (primary, ok_handler()),
            "w2": (w2, _failing_connect_handler),
        },
        generations=store,
    )
    results = await pool.queue_all()
    assert [entry.worker_id for entry in results] == ["primary", "w2"]
    assert results[0] == WorkerQueue("primary", {"queue": []}, None)
    assert results[1].worker_id == "w2"
    assert results[1].queue is None
    assert results[1].error
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_failing_bump_and_failing_save_never_raise():
    primary = _worker("primary")

    def status_500(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(500, text="down")
        return httpx.Response(404)

    down_store = _FakeGenerationStore(bump_raises=True)
    pool, _requests = make_pool(
        {"primary": (primary, status_500)},
        eligible=False,
        generations=down_store,
    )
    caps = await pool.probe_worker("primary")
    assert caps.reachable is False
    assert pool.health.get("primary").last_probe_ok is False
    await pool.aclose()

    up_store = _FakeGenerationStore(save_raises_times=5)
    pool2, _requests2 = make_pool(
        {"primary": (primary, ok_handler())},
        eligible=False,
        generations=up_store,
    )
    caps2 = await pool2.probe_worker("primary")
    assert caps2.reachable is True
    assert pool2.health.get("primary").caps is caps2
    assert up_store.saves == []
    await pool2.aclose()


@pytest.mark.asyncio
async def test_save_caps_only_when_changed(tmp_path):
    db = tmp_path / "g.db"
    run_migrations(db)
    real = GenerationStore(db)
    try:
        counting = _CountingStore(real)
        state = {"version": "Subgen 2026.12.4, stable-ts 0.7"}

        def handler(req: httpx.Request) -> httpx.Response:
            if req.method == "GET" and req.url.path == "/status":
                return httpx.Response(200, json={"version": state["version"]})
            return ok_handler(state["version"])(req)

        primary = _worker("primary")
        pool, _requests = make_pool(
            {"primary": (primary, handler)},
            eligible=False,
            generations=counting,
        )
        await pool.probe_worker("primary")
        await pool.probe_worker("primary")
        assert len(counting.save_calls) == 1

        state["version"] = "Subgen 2026.12.5, stable-ts 0.7"
        await pool.probe_worker("primary")
        assert len(counting.save_calls) == 2
        assert json.loads(counting.save_calls[1][1])["version"] == "2026.12.5"
        await pool.aclose()
    finally:
        real.close()


@pytest.mark.asyncio
async def test_failed_save_is_retried_on_next_identical_probe():
    primary = _worker("primary")
    store = _FakeGenerationStore(save_raises_times=1)
    pool, _requests = make_pool(
        {"primary": (primary, ok_handler())},
        eligible=False,
        generations=store,
    )
    caps = await pool.probe_worker("primary")
    assert caps.reachable is True
    assert store.saves == []
    await pool.probe_worker("primary")
    assert len(store.saves) == 1
    await pool.probe_worker("primary")
    assert len(store.saves) == 1
    await pool.aclose()


@pytest.mark.asyncio
async def test_queue_and_status_use_short_timeout_only_when_multi():
    primary = _worker("primary")
    w2 = _worker("w2")

    def batch_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/batch":
            return httpx.Response(200, json={"walked": 1, "queued": 1})
        return ok_handler()(req)

    pool, requests = make_pool(
        {
            "primary": (primary, ok_handler()),
            "w2": (w2, batch_handler),
        }
    )
    await pool.queue(worker_id="w2")
    await pool.status()
    await pool.batch("/d/TV", worker_id="w2")
    assert requests["w2"][0].url.path == "/queue"
    assert requests["w2"][0].extensions["timeout"]["read"] == 10.0
    status_requests = [r for r in requests["primary"] if r.url.path == "/status"]
    assert len(status_requests) == 1
    assert status_requests[0].extensions["timeout"]["read"] == 10.0
    batch_requests = [r for r in requests["w2"] if r.url.path == "/batch"]
    assert len(batch_requests) == 1
    assert batch_requests[0].extensions["timeout"]["read"] != 10.0
    await pool.aclose()

    only = _worker("primary")
    pool1, requests1 = make_pool({"primary": (only, ok_handler())})
    await pool1.queue()
    await pool1.status()
    assert [r.url.path for r in requests1["primary"]] == ["/queue", "/status"]
    for req in requests1["primary"]:
        assert req.extensions["timeout"]["read"] != 10.0
    await pool1.aclose()


def test_combine_caps_base_when_primary_down():
    primary = Worker("primary", "p", "http://p")
    w2 = Worker("w2", "w2", "http://w2")
    down = subgen_client.SubgenCapabilities.unreachable("transport")

    combined = combine_caps([(primary, down), (w2, _ok_caps(version="b"))])
    assert combined.reachable is True
    assert combined.version == "b"
    assert combined.probe_failure is None

    combined = combine_caps([(primary, _ok_caps(version="a")), (w2, _ok_caps(version="b"))])
    assert combined.version == "a"

    other_down = subgen_client.SubgenCapabilities.unreachable("http_500")
    combined = combine_caps([(primary, down), (w2, other_down)])
    assert combined.reachable is False
    assert combined.probe_failure == "transport"


@pytest.mark.asyncio
async def test_probe_capabilities_primary_500_w2_up_is_reachable_without_failure():
    primary = _worker("primary")
    w2 = _worker("w2")

    def primary_down(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(500, text="down")
        return httpx.Response(404)

    def w2_up(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(200, json={"version": "Subgen 2026.12.4, stable-ts 0.7"})
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(200, json={"queued": [], "processing": []})
        return httpx.Response(404)

    pool, _requests = make_pool(
        {"primary": (primary, primary_down), "w2": (w2, w2_up)},
        eligible=False,
    )
    result = await pool.probe_capabilities()
    assert result.reachable is True
    assert result.probe_failure is None
    assert result.version == "2026.12.4"
    await pool.aclose()


@pytest.mark.asyncio
async def test_primary_paths_are_never_rewritten(two_libraries):
    primary = Worker("primary", "p", "http://p:9000")
    pool, requests = make_pool({"primary": (primary, ok_handler())}, eligible=False)
    result = await pool.detect_language_robust("/media//TV/a.mkv")
    assert result == {"language": "en"}
    assert requests["primary"][0].url.path == "/detect_language_robust"
    assert requests["primary"][0].url.params["path"] == "/media//TV/a.mkv"
    text = await pool.asr(path="/media/TV//")
    assert text == "1\n00:00:00,000 --> 00:00:01,000\nhi\n"
    asr_req = requests["primary"][1]
    assert asr_req.url.path == "/asr"
    assert asr_req.url.params["path"] == "/media/TV//"
    await pool.aclose()

    overridden = Worker("primary", "p", "http://p:9000", path_overrides={"disk2": None})
    pool2, requests2 = make_pool({"primary": (overridden, ok_handler())}, eligible=False)
    result2 = await pool2.detect_language_robust("/media2/Movies/film.mkv")
    assert result2 == {"language": "en"}
    assert requests2["primary"][0].url.params["path"] == "/media2/Movies/film.mkv"
    await pool2.aclose()


@pytest.mark.asyncio
async def test_probe_capabilities_probes_are_concurrent():
    primary = _worker("primary")
    w2 = _worker("w2")

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            await asyncio.sleep(0.3)
            return httpx.Response(200, json={"version": "Subgen 2026.12.4, stable-ts 0.7"})
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(200, json={"queued": [], "processing": []})
        return httpx.Response(404)

    pool, _requests = make_pool({"primary": (primary, handler), "w2": (w2, handler)}, eligible=False)
    started = time.monotonic()
    result = await pool.probe_capabilities()
    elapsed = time.monotonic() - started
    assert result.reachable is True
    assert elapsed < 0.55
    await pool.aclose()


@pytest.mark.asyncio
async def test_rebuild_reuses_app_health_book(monkeypatch, tmp_path):
    from subarr.routers.onboarding import _rebuild_runtime_clients
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import WorkerRegistry

    store = tmp_path / "overrides.json"
    store.write_text(
        json.dumps(
            {
                "subgen_workers": [
                    {"id": "primary"},
                    {"id": "w2", "url": "http://w2:9000"},
                ]
            }
        )
    )
    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(store))
    registry = WorkerRegistry()
    book = WorkerHealthBook()

    class _OldPool:
        async def aclose(self):
            return None

    state = SimpleNamespace(
        subgen_workers=registry,
        worker_health=book,
        subgen_generations=None,
        subgen=_OldPool(),
    )
    await _rebuild_runtime_clients(state, reprobe=False)
    assert state.subgen.health is book
    await state.subgen.aclose()


def test_mark_submitted_without_worker_args_nulls_existing_worker(tmp_path: Path):
    db = tmp_path / "w.db"
    run_migrations(db)
    store = PendingQueueStore(db)
    try:
        job = store.enqueue("/m/a.mkv", source="manual")
        assert store.mark_submitted(job.id, worker_id="w2", generation=3) is True
        got = store.get(job.id)
        assert got.worker_id == "w2"
        assert got.submitted_generation == 3
        assert store.mark_submitted(job.id) is True
        got = store.get(job.id)
        assert got.worker_id is None
        assert got.submitted_generation is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_one_worker_ignores_health_and_mounts(two_libraries):
    health = WorkerHealthBook()
    primary = Worker("primary", "p", "http://p:9000")
    pool, requests = make_pool(
        {"primary": (primary, ok_handler())},
        health=health,
        eligible=False,
    )
    for _ in range(2):
        health.record_probe("primary", subgen_client.SubgenCapabilities.unreachable())
    assert pool.health.is_eligible("primary") is False
    assert await pool.detect_language_robust("/media/TV/a.mkv") == {"language": "en"}
    assert await pool.asr(path="/media/TV/a.mkv") == "1\n00:00:00,000 --> 00:00:01,000\nhi\n"
    assert [r.url.path for r in requests["primary"]] == ["/detect_language_robust", "/asr"]
    await pool.aclose()

    overridden = Worker("primary", "p", "http://p:9000", path_overrides={"disk2": None})
    pool2, requests2 = make_pool(
        {"primary": (overridden, ok_handler())},
        health=health,
        eligible=False,
    )
    assert await pool2.detect_language_robust("/media2/Movies/film.mkv") == {"language": "en"}
    assert await pool2.asr(path="/media2/Movies/film.mkv") == "1\n00:00:00,000 --> 00:00:01,000\nhi\n"
    assert requests2["primary"][0].url.params["path"] == "/media2/Movies/film.mkv"
    await pool2.aclose()


def test_combine_base_falls_back_to_first_probed_when_none_reachable_and_primary_unprobed():
    import dataclasses

    from subarr.subgen_caps import combine_caps

    w2 = Worker("w2", "w2", "http://w2:9000")
    w3 = Worker("w3", "w3", "http://w3:9000")
    primary = Worker("primary", "subgen", "http://subgen.test:9000")
    down2 = dataclasses.replace(subgen_client.SubgenCapabilities.unreachable("transport"))
    down3 = dataclasses.replace(subgen_client.SubgenCapabilities.unreachable("http_500"))
    combined = combine_caps([(primary, None), (w2, down2), (w3, down3)])
    assert combined.reachable is False
    assert combined.probe_failure == "transport"
