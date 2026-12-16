"""#698: the feeder must not poll subgen's queue when an idle tick could not
change anything."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from subarr.migrate import run_migrations
from subarr.pending_feeder import PendingQueueFeeder
from subarr.pending_queue import (
    STATUS_DONE,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    PendingQueueStore,
)
from subarr.subgen_client import SubgenUnavailable


class CountingSubgen:
    def __init__(self, queued=None, processing=None, raise_exc=None):
        self._queued = queued or []
        self._processing = processing or []
        self._raise = raise_exc
        self.calls = 0

    async def queue(self):
        self.calls += 1
        if self._raise:
            raise self._raise
        return {
            "queued": self._queued,
            "processing": self._processing,
            "queued_count": len(self._queued),
            "processing_count": len(self._processing),
        }


class SubmitRecorder:
    def __init__(self, fail_paths=None):
        self.calls = []
        self._fail = set(fail_paths or [])

    async def __call__(self, job):
        self.calls.append(job.canonical_path)
        if job.canonical_path in self._fail:
            raise RuntimeError("subgen rejected")


class HealthRecorder:
    def __init__(self):
        self.successes = []
        self.failures = []

    def record_success(self, name, **kw):
        self.successes.append((name, kw))

    def record_failure(self, name, e, **kw):
        self.failures.append((name, e))


@pytest.fixture
def store(tmp_path: Path) -> PendingQueueStore:
    db = tmp_path / "subarr.db"
    run_migrations(db)
    return PendingQueueStore(db)


def _feeder(store, subgen, submit, *, target=2, paused=False):
    return PendingQueueFeeder(
        store=store,
        subgen_provider=lambda: subgen,
        submit_job=submit,
        target_depth_provider=lambda: target,
        paused_provider=lambda: paused,
    )


@pytest.mark.asyncio
async def test_empty_store_makes_no_queue_call(store):
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    n = await _feeder(store, subgen, rec).tick()
    assert n == 0
    assert subgen.calls == 0
    assert rec.calls == []


@pytest.mark.asyncio
async def test_only_error_row_makes_no_queue_call(store):
    job = store.enqueue("TV/err.mkv", source="gaps")
    store.set_status(job.id, STATUS_ERROR, error="bad")
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    await _feeder(store, subgen, rec).tick()
    assert subgen.calls == 0
    assert rec.calls == []


@pytest.mark.asyncio
async def test_only_done_row_makes_no_queue_call(store):
    job = store.enqueue("TV/done.mkv", source="gaps")
    store.set_status(job.id, STATUS_DONE)
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    await _feeder(store, subgen, rec).tick()
    assert subgen.calls == 0
    assert rec.calls == []


@pytest.mark.asyncio
async def test_pending_row_is_submitted_and_queue_is_read(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    n = await _feeder(store, subgen, rec).tick()
    assert n == 1
    assert subgen.calls == 1
    assert rec.calls == ["TV/a.mkv"]
    assert store.get(job.id).status == STATUS_SUBMITTED


@pytest.mark.asyncio
async def test_just_submitted_row_still_reads_queue_and_stays(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id)
    subgen = CountingSubgen()  # queue empty
    rec = SubmitRecorder()
    await _feeder(store, subgen, rec).tick()
    assert subgen.calls == 1
    assert store.get(job.id) is not None
    assert store.get(job.id).status == STATUS_SUBMITTED


@pytest.mark.asyncio
async def test_old_submitted_row_read_then_removed_then_idle(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id)
    store._conn.execute("UPDATE pending_queue SET submitted_at = ? WHERE id = ?", (time.time() - 120, job.id))
    subgen = CountingSubgen()  # subgen no longer has it
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    await feeder.tick()
    assert subgen.calls == 1
    assert store.get(job.id) is None
    await feeder.tick()
    assert subgen.calls == 1


@pytest.mark.asyncio
async def test_inflight_reservation_alone_still_reads_queue(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    await feeder.tick()
    assert subgen.calls == 1
    store.remove(job.id)
    await feeder.tick()
    assert subgen.calls == 2
    feeder.release_inflight("TV/a.mkv")
    await feeder.tick()
    assert subgen.calls == 2


@pytest.mark.asyncio
async def test_inflight_reservation_expiry_makes_one_more_call(store, monkeypatch):
    import subarr.pending_feeder as pf

    clock = {"t": 1000.0}
    monkeypatch.setattr(pf.time, "monotonic", lambda: clock["t"])
    job = store.enqueue("TV/a.mkv", source="gaps")
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    await feeder.tick()
    assert subgen.calls == 1
    store.remove(job.id)
    await feeder.tick()
    assert subgen.calls == 2
    clock["t"] += pf.INFLIGHT_GRACE_S
    await feeder.tick()
    assert subgen.calls == 3
    assert feeder._inflight == {}
    await feeder.tick()
    assert subgen.calls == 3


@pytest.mark.asyncio
async def test_paused_with_pending_row_makes_no_queue_call(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    n = await _feeder(store, subgen, rec, paused=True).tick()
    assert n == 0
    assert subgen.calls == 0
    assert store.get(job.id).status == STATUS_PENDING


@pytest.mark.asyncio
async def test_idle_then_work_makes_one_call(store):
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    await feeder.tick()
    assert subgen.calls == 0
    job = store.enqueue("TV/a.mkv", source="gaps")
    n = await feeder.tick()
    assert n == 1
    assert subgen.calls == 1
    assert rec.calls == ["TV/a.mkv"]
    assert store.get(job.id).status == STATUS_SUBMITTED


@pytest.mark.asyncio
async def test_failure_then_retry_calls_again(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id)
    subgen = CountingSubgen(raise_exc=SubgenUnavailable("down"))
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    n = await feeder.tick()
    assert n == 0
    assert store.get(job.id).status == STATUS_SUBMITTED
    await feeder.tick()
    assert subgen.calls == 2


@pytest.mark.asyncio
async def test_loop_without_kick_submits_new_work(store):
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    feeder._interval_s = 0.02
    feeder.start()
    try:
        await asyncio.sleep(0.1)
        assert subgen.calls == 0
        job = store.enqueue("TV/a.mkv", source="gaps")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if store.get(job.id).status == STATUS_SUBMITTED:
                break
            await asyncio.sleep(0.02)
        assert store.get(job.id).status == STATUS_SUBMITTED
        assert rec.calls == ["TV/a.mkv"]
    finally:
        await feeder.stop()


@pytest.mark.asyncio
async def test_idle_loop_still_reports_health(store):
    health = HealthRecorder()
    subgen = CountingSubgen()
    rec = SubmitRecorder()
    feeder = _feeder(store, subgen, rec)
    feeder._health = health
    feeder._interval_s = 0.02
    feeder.start()
    try:
        await asyncio.sleep(0.1)
    finally:
        await feeder.stop()
    assert any(name == "queue-feeder" for name, _ in health.successes)
    assert health.failures == []
    assert subgen.calls == 0


def test_has_active_empty_store(store):
    assert store.has_active() is False


def test_has_active_with_pending_row(store):
    store.enqueue("TV/a.mkv", source="gaps")
    assert store.has_active() is True


def test_has_active_with_submitted_row(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.mark_submitted(job.id)
    assert store.has_active() is True


def test_has_active_with_only_done_row(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.set_status(job.id, STATUS_DONE)
    assert store.has_active() is False


def test_has_active_with_only_error_row(store):
    job = store.enqueue("TV/a.mkv", source="gaps")
    store.set_status(job.id, STATUS_ERROR)
    assert store.has_active() is False


def test_has_active_with_error_and_pending_rows(store):
    done = store.enqueue("TV/err.mkv", source="gaps")
    store.set_status(done.id, STATUS_ERROR)
    store.enqueue("TV/pending.mkv", source="gaps")
    assert store.has_active() is True
