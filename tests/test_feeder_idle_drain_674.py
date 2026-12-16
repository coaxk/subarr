"""#674 x #698: the idle-feeder skip must not stall a drain.

#698 makes tick() return before reading subgen's queue when the store has no
pending or submitted row. With several workers the drain tick runs inside
tick(), so a worker whose last job left the store through the watcher or a
webhook would sit in "draining" forever. The skip now holds only while no
worker is draining.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from pool_helpers import make_pool

from subarr.migrate import run_migrations
from subarr.pending_feeder import PendingQueueFeeder
from subarr.pending_queue import PendingQueueStore
from subarr.subgen_workers import Worker


def _queue_handler(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/queue":
        return httpx.Response(
            200, json={"queued": [], "processing": [], "queued_count": 0, "processing_count": 0}
        )
    return httpx.Response(404)


class _DrainRecorder:
    def __init__(self):
        self.calls = []

    async def drain_tick(self, queues=None):
        self.calls.append(sorted(queues or {}))
        return False


async def _submit(job):  # pragma: no cover - nothing pending in these tests
    raise AssertionError("no job should be submitted")


@pytest.fixture
def store(tmp_path: Path) -> PendingQueueStore:
    db = tmp_path / "subarr.db"
    run_migrations(db)
    return PendingQueueStore(db)


def _feeder(store, pool, control):
    return PendingQueueFeeder(
        store=store,
        subgen_provider=lambda: pool,
        submit_job=_submit,
        worker_control=control,
    )


def _pool(w2_state):
    return make_pool(
        {
            "primary": (Worker("primary", "subgen", "http://subgen.test:9000"), _queue_handler),
            "w2": (Worker("w2", "w2", "http://w2.test:9000", state=w2_state), _queue_handler),
        }
    )


@pytest.mark.asyncio
async def test_empty_store_with_draining_worker_still_runs_drain_tick(store):
    pool, requests = _pool("draining")
    control = _DrainRecorder()
    try:
        await _feeder(store, pool, control).tick()
    finally:
        await pool.aclose()
    assert control.calls == [["primary", "w2"]]
    assert len(requests["w2"]) == 1


@pytest.mark.asyncio
async def test_empty_store_without_draining_worker_stays_idle(store):
    pool, requests = _pool("active")
    control = _DrainRecorder()
    try:
        await _feeder(store, pool, control).tick()
    finally:
        await pool.aclose()
    assert control.calls == []
    assert requests["primary"] == [] and requests["w2"] == []


@pytest.mark.asyncio
async def test_empty_store_draining_worker_without_control_stays_idle(store):
    # No WorkerControl wired (tests, legacy callers): nothing could drain, so #698 holds.
    pool, requests = _pool("draining")
    try:
        await _feeder(store, pool, None).tick()
    finally:
        await pool.aclose()
    assert requests["primary"] == [] and requests["w2"] == []
