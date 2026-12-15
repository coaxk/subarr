"""Shared helpers for SubgenPool tests (#674, #679)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from subarr.subgen_generations import GenerationStore
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_pool import SubgenPool
    from subarr.subgen_workers import Worker


def ok_handler(
    version: str = "Subgen 2026.12.4, stable-ts 0.7", queue: dict | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """Return a handler answering every endpoint SubgenPool may call with 200."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status":
            return httpx.Response(200, json={"version": version})
        if req.method == "GET" and req.url.path == "/queue":
            return httpx.Response(200, json=queue or {"queue": []})
        if req.method == "POST" and req.url.path == "/detect_language_robust":
            return httpx.Response(200, json={"language": "en"})
        if req.method == "POST" and req.url.path == "/asr":
            return httpx.Response(200, text="1\n00:00:00,000 --> 00:00:01,000\nhi\n")
        if req.method == "POST" and req.url.path == "/config":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404)

    return handler


def make_pool(
    specs: dict[str, tuple[Worker, Callable[[httpx.Request], httpx.Response]]],
    *,
    health: WorkerHealthBook | None = None,
    eligible: bool = True,
    generations: GenerationStore | None = None,
) -> tuple[SubgenPool, dict[str, list[httpx.Request]]]:
    """Build a SubgenPool whose per-worker clients use recording MockTransports.

    Worker order in the pool is the dict order. When `eligible` is true every
    worker is marked probed-ok in the health book with reachable caps.
    """
    from subarr import subgen_client
    from subarr.subgen_client import SubgenCapabilities
    from subarr.subgen_health import WorkerHealthBook
    from subarr.subgen_pool import SubgenPool

    if health is None:
        health = WorkerHealthBook()

    requests: dict[str, list[httpx.Request]] = {}
    workers = [worker for worker, _handler in specs.values()]

    def factory(worker: Worker) -> subgen_client.SubgenClient:
        recorded: list[httpx.Request] = []
        requests[worker.id] = recorded
        inner = specs[worker.id][1]

        def recording(req: httpx.Request) -> httpx.Response:
            recorded.append(req)
            return inner(req)

        client = subgen_client.SubgenClient(base_url=worker.url)
        client._client = httpx.AsyncClient(
            base_url=worker.url,
            transport=httpx.MockTransport(recording),
            timeout=client._client.timeout,
        )
        return client

    pool = SubgenPool(
        workers,
        health=health,
        generations=generations,
        client_factory=factory,
    )

    if eligible:
        caps = dataclasses.replace(
            SubgenCapabilities.unreachable(),
            reachable=True,
            has_queue=True,
            has_batch=True,
            version="v",
        )
        for worker in workers:
            health.record_probe(worker.id, caps)

    return pool, requests
