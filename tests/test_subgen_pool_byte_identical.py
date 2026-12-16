"""A one-worker pool is byte-identical to a bare SubgenClient (#674, #679)."""

from __future__ import annotations

import httpx
import pytest
from pool_helpers import make_pool

from subarr import subgen_client
from subarr.subgen_workers import Worker

BASE = "http://fake:9000"


def _handler(req: httpx.Request) -> httpx.Response:
    if req.method == "GET" and req.url.path == "/status":
        return httpx.Response(200, json={"version": "Subgen 2026.12.4, stable-ts 0.7"})
    if req.method == "GET" and req.url.path == "/queue":
        return httpx.Response(
            200,
            json={
                "queued": [],
                "processing": [],
                "capabilities": {"queue_cancel": True, "per_request_task": True},
            },
        )
    if req.method == "POST" and req.url.path == "/batch":
        return httpx.Response(200, json={"walked": 1, "queued": 1, "skipped": 0})
    if req.method == "POST" and req.url.path == "/queue/cancel":
        return httpx.Response(200, json={"cancelled": True})
    if req.method == "POST" and req.url.path == "/detect_language_robust":
        return httpx.Response(200, json={"language": "en", "chunks": []})
    if req.method == "POST" and req.url.path == "/asr":
        return httpx.Response(
            200,
            text="1\n00:00:00,000 --> 00:00:01,000\nhi\n",
            headers={"x-detected-language": "fr"},
        )
    if req.method == "POST" and req.url.path == "/config":
        return httpx.Response(200, json={"status": "ok"})
    return httpx.Response(404)


def _bare_client(handler):
    client = subgen_client.SubgenClient(base_url=BASE)
    client._client = httpx.AsyncClient(
        base_url=BASE,
        transport=httpx.MockTransport(handler),
        timeout=client._client.timeout,
    )
    return client


async def _script(api):
    results = []
    results.append(await api.probe_capabilities())
    results.append(await api.queue())
    results.append(
        await api.batch(
            "/media/TV/Show",
            reverse=False,
            audio_language_override="fr",
            task="translate",
            ignore_forced=True,
            bypass_skip=True,
        )
    )
    results.append(await api.queue_cancel("/media/TV/Show/a.mkv"))
    results.append(await api.status())
    results.append(await api.detect_language_robust("/media/TV/Show/a.mkv", track=1))
    results.append(await api.asr(path="/media/TV/Show/a.mkv", return_language=True))
    results.append(await api.post_config(model="turbo"))
    return results


def _fingerprint(requests: list[httpx.Request]):
    return [(r.method, str(r.url), r.content, r.extensions.get("timeout")) for r in requests]


@pytest.mark.asyncio
async def test_single_worker_pool_sends_identical_requests():
    recorded: list[httpx.Request] = []

    def recording(req: httpx.Request) -> httpx.Response:
        recorded.append(req)
        return _handler(req)

    client = _bare_client(recording)
    await _script(client)
    client_requests = list(recorded)
    recorded.clear()
    await client.aclose()

    worker = Worker("primary", "subgen", BASE)
    pool, _pool_requests = make_pool({"primary": (worker, recording)})
    await _script(pool)
    pool_requests = list(recorded)
    await pool.aclose()

    assert _fingerprint(pool_requests) == _fingerprint(client_requests)


@pytest.mark.asyncio
async def test_single_worker_pool_returns_identical_values():
    def ok(req: httpx.Request) -> httpx.Response:
        return _handler(req)

    client = _bare_client(ok)
    client_results = await _script(client)
    await client.aclose()

    worker = Worker("primary", "subgen", BASE)
    pool, _ = make_pool({"primary": (worker, ok)})
    pool_results = await _script(pool)
    await pool.aclose()

    assert pool_results == client_results


@pytest.mark.asyncio
async def test_single_worker_pool_raises_same_type_on_queue_500():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(500, text="boom")
        return _handler(req)

    client = _bare_client(handler)
    with pytest.raises(Exception) as client_exc:
        await client.queue()
    await client.aclose()

    worker = Worker("primary", "subgen", BASE)
    pool, _ = make_pool({"primary": (worker, handler)})
    with pytest.raises(Exception) as pool_exc:
        await pool.queue()
    await pool.aclose()

    assert type(pool_exc.value) is type(client_exc.value)
    assert isinstance(pool_exc.value, subgen_client.SubgenUnavailable)


@pytest.mark.asyncio
async def test_single_worker_pool_raises_same_type_on_status_connect_error():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            raise httpx.ConnectError("refused", request=req)
        return _handler(req)

    client = _bare_client(handler)
    with pytest.raises(Exception) as client_exc:
        await client.status()
    await client.aclose()

    worker = Worker("primary", "subgen", BASE)
    pool, _ = make_pool({"primary": (worker, handler)})
    with pytest.raises(Exception) as pool_exc:
        await pool.status()
    await pool.aclose()

    assert type(pool_exc.value) is type(client_exc.value)
    assert isinstance(pool_exc.value, subgen_client.SubgenUnavailable)
