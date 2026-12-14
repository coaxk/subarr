"""Tests for the per-worker health book (#674, #679)."""

from __future__ import annotations

import dataclasses

from subarr import subgen_health
from subarr.subgen_client import SubgenCapabilities
from subarr.subgen_health import WorkerHealthBook


def _ok_caps(**kw) -> SubgenCapabilities:
    return dataclasses.replace(
        SubgenCapabilities.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        version="v",
        **kw,
    )


def test_two_failures_return_prior_count_and_keep_first_since():
    book = WorkerHealthBook()
    failed = SubgenCapabilities.unreachable("refused")
    assert book.record_probe("w2", failed, now_mono=100.0, now_wall=200.0) == 0
    assert book.record_probe("w2", failed, now_mono=110.0, now_wall=220.0) == 1
    runtime = book.get("w2")
    assert runtime.consecutive_unreachable == 2
    assert runtime.unreachable_since_mono == 100.0
    assert runtime.unreachable_since_wall == 200.0
    assert runtime.last_failure_cause == "refused"


def test_success_after_failures_resets_and_returns_prior_count():
    book = WorkerHealthBook()
    failed = SubgenCapabilities.unreachable("tls")
    book.record_probe("w2", failed, now_mono=1.0, now_wall=2.0)
    book.record_probe("w2", failed, now_mono=3.0, now_wall=4.0)
    assert book.record_probe("w2", _ok_caps(), now_mono=5.0, now_wall=6.0) == 2
    runtime = book.get("w2")
    assert runtime.consecutive_unreachable == 0
    assert runtime.unreachable_since_mono is None
    assert runtime.unreachable_since_wall is None
    assert runtime.last_failure_cause is None


def test_is_eligible_requires_successful_probe():
    book = WorkerHealthBook()
    assert book.is_eligible("w2") is False
    book.record_probe("w2", SubgenCapabilities.unreachable("refused"), now_mono=1.0, now_wall=2.0)
    assert book.is_eligible("w2") is False
    book.record_probe("w2", _ok_caps(), now_mono=3.0, now_wall=4.0)
    assert book.is_eligible("w2") is True
    book.record_probe("w2", SubgenCapabilities.unreachable("timeout"), now_mono=5.0, now_wall=6.0)
    assert book.is_eligible("w2") is False


def test_failed_probe_keeps_old_caps_object():
    book = WorkerHealthBook()
    good = _ok_caps()
    book.record_probe("w2", good, now_mono=1.0, now_wall=2.0)
    book.record_probe("w2", SubgenCapabilities.unreachable("dns"), now_mono=3.0, now_wall=4.0)
    assert book.get("w2").caps is good


def test_seed_caps_is_not_probed():
    book = WorkerHealthBook()
    caps = _ok_caps()
    book.seed_caps("w2", caps)
    runtime = book.get("w2")
    assert runtime.caps is caps
    assert runtime.probed is False
    assert book.is_eligible("w2") is False


def test_drop_forgets_worker_and_unknown_is_noop():
    book = WorkerHealthBook()
    book.record_probe("w2", _ok_caps(), now_mono=1.0, now_wall=2.0)
    book.drop("w2")
    runtime = book.get("w2")
    assert runtime.probed is False
    assert runtime.caps is None
    book.drop("never-seen")


def test_record_probe_default_now_uses_monotonic_and_time(monkeypatch):
    monkeypatch.setattr(subgen_health.time, "monotonic", lambda: 1234.5)
    monkeypatch.setattr(subgen_health.time, "time", lambda: 5678.5)
    book = WorkerHealthBook()
    book.record_probe("w2", SubgenCapabilities.unreachable("refused"))
    runtime = book.get("w2")
    assert runtime.unreachable_since_mono == 1234.5
    assert runtime.unreachable_since_wall == 5678.5
