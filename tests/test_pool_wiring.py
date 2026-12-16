"""Multi-worker SubgenPool wiring into the running app (#674, #679)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from subarr import subgen_client
from subarr.subgen_workers import Worker


class _OldPool:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


def _write_workers_store(tmp_path):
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
    return store


# ── app boot with the stub subgen client ─────────────────────────────────────

_BOOT_REQUESTS: list[httpx.Request] = []


def _boot_probe_handler(req: httpx.Request) -> httpx.Response:
    _BOOT_REQUESTS.append(req)
    if req.method == "GET" and req.url.path == "/status":
        return httpx.Response(200, json={"version": "Subgen 2026.05.3, stable-ts 0.7"})
    if req.method == "GET" and req.url.path == "/queue":
        return httpx.Response(200, json={"queued": [], "processing": []})
    return httpx.Response(404)


def test_app_boot_builds_one_worker_pool(app_with_stub):
    from subarr.subgen_pool import SubgenPool

    state = app_with_stub.app.state
    assert isinstance(state.subgen, SubgenPool)
    assert [w.id for w in state.subgen.workers] == ["primary"]
    assert state.subgen_caps is state.subgen.caps("primary")
    assert state.subgen_caps.reachable is True


def test_boot_bumps_generation_for_primary(app_with_stub):
    state = app_with_stub.app.state
    assert state.subgen_generations.get("primary") >= 1


@pytest.fixture
def no_background_subgen_polls(monkeypatch):
    from subarr import pending_feeder

    async def _noop_tick(self):
        return 0

    monkeypatch.setattr(pending_feeder.PendingQueueFeeder, "tick", _noop_tick)


@pytest.mark.subgen(handler=_boot_probe_handler)
def test_boot_probe_is_status_then_queue_without_short_timeout(
    no_dashboard_warm, no_background_subgen_polls, app_with_stub
):
    assert [(r.method, r.url.path) for r in _BOOT_REQUESTS] == [
        ("GET", "/status"),
        ("GET", "/queue"),
    ]
    assert all(r.extensions["timeout"]["read"] != 10.0 for r in _BOOT_REQUESTS)


def test_health_endpoint_subgen_block_keys_unchanged(app_with_stub):
    resp = app_with_stub.get("/api/integrations/health")
    assert resp.status_code == 200
    block = resp.json()["subgen"]
    expected = set(subgen_client.SubgenCapabilities.unreachable().to_dict()) | {"name"}
    assert set(block) == expected
    assert block["reachable"] is True


# ── one-worker regression in the pool itself ─────────────────────────────────


@pytest.mark.asyncio
async def test_probe_capabilities_single_worker_returns_fresh_probe_not_seeded_caps():
    from pool_helpers import make_pool

    def fail_status(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(500, text="nope")
        return httpx.Response(200, json={"queued": [], "processing": []})

    primary = Worker("primary", "subgen", "http://primary:9000")
    pool, _requests = make_pool({"primary": (primary, fail_status)}, eligible=True)
    seeded = pool.caps("primary")
    assert seeded is not None and seeded.reachable is True

    result = await pool.probe_capabilities()
    assert result.reachable is False
    assert result.probe_failure is not None
    assert result is not seeded
    await pool.aclose()

    bare = subgen_client.SubgenClient(base_url=primary.url)
    bare._client = httpx.AsyncClient(
        base_url=primary.url,
        transport=httpx.MockTransport(fail_status),
        timeout=bare._client.timeout,
    )
    expected = await bare.probe_capabilities()
    await bare.aclose()

    pool2, _requests2 = make_pool({"primary": (primary, fail_status)}, eligible=False)
    got = await pool2.probe_capabilities()
    assert got.reachable is False
    assert got.probe_failure == expected.probe_failure
    await pool2.aclose()


@pytest.mark.asyncio
async def test_probe_capabilities_two_workers_unreachable_w2_excluded():
    from pool_helpers import make_pool

    def primary_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(200, json={"version": "Subgen 2026.12.4, stable-ts 0.7"})
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(
                200,
                json={
                    "queued": [],
                    "processing": [],
                    "capabilities": {"queue_cancel": True},
                },
            )
        return httpx.Response(404)

    def w2_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(500, text="down")
        return httpx.Response(404)

    primary = Worker("primary", "subgen", "http://primary:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    pool, _requests = make_pool(
        {"primary": (primary, primary_handler), "w2": (w2, w2_handler)},
        eligible=False,
    )
    combined = await pool.probe_capabilities()
    assert combined.reachable is True
    assert combined.queue_cancel is True
    await pool.aclose()


def test_make_client_factory_primary_no_args_other_base_url():
    from subarr.subgen_pool import make_client_factory

    calls = []

    class RecordingClient:
        def __init__(self, *args, **kwargs):
            calls.append((args, kwargs))

    factory = make_client_factory(RecordingClient)
    primary = Worker("primary", "subgen", "http://primary:9000")
    w2 = Worker("w2", "w2", "http://w2:9000")
    first = factory(primary)
    second = factory(w2)
    assert isinstance(first, RecordingClient)
    assert isinstance(second, RecordingClient)
    assert calls == [((), {}), ((), {"base_url": "http://w2:9000"})]


# ── onboarding live reload ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rebuild_with_registry_builds_new_pool_and_closes_old(monkeypatch, tmp_path):
    from subarr.routers.onboarding import _rebuild_runtime_clients
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_pool import SubgenPool
    from subarr.subgen_workers import WorkerRegistry

    store = _write_workers_store(tmp_path)
    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(store))
    registry = WorkerRegistry()
    assert [w.id for w in registry.workers] == ["primary", "w2"]

    old = _OldPool()
    state = SimpleNamespace(
        subgen_workers=registry,
        worker_health=WorkerHealthBook(),
        subgen_generations=None,
        subgen=old,
    )
    await _rebuild_runtime_clients(state, reprobe=False)
    assert isinstance(state.subgen, SubgenPool)
    assert [w.id for w in state.subgen.workers] == ["primary", "w2"]
    assert state.subgen is not old
    assert old.closed == 1
    await state.subgen.aclose()


@pytest.mark.asyncio
async def test_rebuild_store_read_failure_keeps_loaded_workers(monkeypatch, tmp_path):
    from subarr import config_store
    from subarr.routers.onboarding import _rebuild_runtime_clients
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import WorkerRegistry

    store = _write_workers_store(tmp_path)
    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(store))
    registry = WorkerRegistry()
    assert [w.id for w in registry.workers] == ["primary", "w2"]

    monkeypatch.setattr(config_store, "load_overrides_result", lambda: ({}, False))

    old = _OldPool()
    state = SimpleNamespace(
        subgen_workers=registry,
        worker_health=WorkerHealthBook(),
        subgen_generations=None,
        subgen=old,
    )
    await _rebuild_runtime_clients(state, reprobe=False)
    assert [w.id for w in state.subgen.workers] == ["primary", "w2"]
    assert old.closed == 1
    await state.subgen.aclose()


@pytest.mark.asyncio
async def test_rebuild_without_registry_keeps_legacy_client_path():
    from subarr.routers.onboarding import _rebuild_runtime_clients
    from subarr.subgen_pool import SubgenPool

    old = _OldPool()
    state = SimpleNamespace(subgen=old)
    await _rebuild_runtime_clients(state, reprobe=False)
    assert isinstance(state.subgen, subgen_client.SubgenClient)
    assert not isinstance(state.subgen, SubgenPool)
    assert old.closed == 1
    await state.subgen.aclose()


# ── boot seeding from saved caps, and shutdown (review additions) ────────────

_DOWN_STATUS_HANDLER_HITS: list[str] = []


def _status_500_handler(req: httpx.Request) -> httpx.Response:
    _DOWN_STATUS_HANDLER_HITS.append(req.url.path)
    return httpx.Response(500, text="down")


@pytest.fixture
def saved_primary_caps(subarr_env):
    """Store last-good caps for the primary BEFORE the app boots."""
    from subarr.config import settings
    from subarr.migrate import run_migrations
    from subarr.subgen_caps import caps_to_json
    from subarr.subgen_generations import GenerationStore

    run_migrations(settings.db_path)
    import dataclasses

    caps = dataclasses.replace(
        subgen_client.SubgenCapabilities.unreachable(),
        reachable=True,
        probe_failure=None,
        has_queue=True,
    )
    store = GenerationStore(settings.db_path)
    store.save_caps("primary", caps_to_json(caps))
    store.close()
    return caps


@pytest.mark.subgen(handler=_status_500_handler)
def test_boot_seeds_book_from_saved_caps_but_reports_fresh_probe(
    no_dashboard_warm, saved_primary_caps, app_with_stub
):
    state = app_with_stub.app.state
    # The book was seeded from the db (a failed probe keeps previous caps).
    seeded = state.worker_health.get("primary").caps
    # Compare fields: subarr_env reloads subgen_client, so the class objects
    # differ between this module's import and the app's.
    import dataclasses

    assert seeded is not None
    assert dataclasses.asdict(seeded) == dataclasses.asdict(saved_primary_caps)
    # ...but what the app reports is the fresh boot probe: subgen is down.
    assert state.subgen_caps.reachable is False
    assert state.subgen_caps.probe_failure is not None


@pytest.fixture
def garbage_saved_caps(subarr_env):
    from subarr.config import settings
    from subarr.migrate import run_migrations
    from subarr.subgen_generations import GenerationStore

    run_migrations(settings.db_path)
    store = GenerationStore(settings.db_path)
    store.save_caps("primary", "{not json")
    store.close()


@pytest.mark.subgen(handler=_status_500_handler)
def test_boot_ignores_unreadable_saved_caps(no_dashboard_warm, garbage_saved_caps, app_with_stub):
    state = app_with_stub.app.state
    # Malformed JSON seeds nothing; the failed probe keeps "nothing".
    assert state.worker_health.get("primary").caps is None
    assert state.subgen_caps.reachable is False


@pytest.fixture
def generation_store_close_calls(subarr_env, monkeypatch):
    import subarr.app as app_mod

    calls: list[int] = []
    real_close = app_mod.GenerationStore.close

    def _close(self):
        calls.append(1)
        real_close(self)

    monkeypatch.setattr(app_mod.GenerationStore, "close", _close)
    yield calls
    # Teardown runs after app_with_stub's TestClient has shut the app down.
    assert calls == [1], "shutdown must close the GenerationStore once"


def test_shutdown_closes_generation_store(generation_store_close_calls, app_with_stub):
    assert generation_store_close_calls == []


@pytest.mark.asyncio
async def test_rebuild_reloads_the_worker_list_from_the_store(monkeypatch, tmp_path):
    # The wizard saved a second worker after boot: the rebuilt pool must see it.
    from subarr.routers.onboarding import _rebuild_runtime_clients
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_workers import WorkerRegistry

    store = tmp_path / "overrides.json"
    store.write_text(json.dumps({"subgen_workers": [{"id": "primary"}]}))
    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(store))
    registry = WorkerRegistry()
    assert [w.id for w in registry.workers] == ["primary"]

    _write_workers_store(tmp_path)  # same path, now primary + w2
    state = SimpleNamespace(
        subgen_workers=registry,
        worker_health=WorkerHealthBook(),
        subgen_generations=None,
        subgen=_OldPool(),
    )
    await _rebuild_runtime_clients(state, reprobe=False)
    assert [w.id for w in state.subgen.workers] == ["primary", "w2"]
    await state.subgen.aclose()
