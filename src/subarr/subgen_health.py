"""Per-worker probe health bookkeeping (#674, #679)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from .subgen_client import SubgenCapabilities


@dataclass
class WorkerRuntime:
    caps: SubgenCapabilities | None = None
    probed: bool = False
    last_probe_ok: bool | None = None
    consecutive_unreachable: int = 0
    unreachable_since_mono: float | None = None
    unreachable_since_wall: float | None = None
    last_failure_cause: str | None = None


class WorkerHealthBook:
    """Thread-safe runtime health state per worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runtimes: dict[str, WorkerRuntime] = {}

    def _runtime_locked(self, worker_id: str) -> WorkerRuntime:
        runtime = self._runtimes.get(worker_id)
        if runtime is None:
            runtime = WorkerRuntime()
            self._runtimes[worker_id] = runtime
        return runtime

    def get(self, worker_id: str) -> WorkerRuntime:
        with self._lock:
            return self._runtime_locked(worker_id)

    def is_eligible(self, worker_id: str) -> bool:
        with self._lock:
            runtime = self._runtimes.get(worker_id)
            return runtime is not None and runtime.probed and runtime.last_probe_ok is True

    def record_probe(
        self,
        worker_id: str,
        caps: SubgenCapabilities,
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> int:
        """Record one probe result; returns consecutive_unreachable BEFORE it."""
        if now_mono is None:
            now_mono = time.monotonic()
        if now_wall is None:
            now_wall = time.time()
        with self._lock:
            runtime = self._runtime_locked(worker_id)
            previous = runtime.consecutive_unreachable
            runtime.probed = True
            if caps.reachable:
                runtime.caps = caps
                runtime.last_probe_ok = True
                runtime.consecutive_unreachable = 0
                runtime.unreachable_since_mono = None
                runtime.unreachable_since_wall = None
                runtime.last_failure_cause = None
            else:
                runtime.last_probe_ok = False
                runtime.consecutive_unreachable = previous + 1
                if runtime.unreachable_since_mono is None:
                    runtime.unreachable_since_mono = now_mono
                if runtime.unreachable_since_wall is None:
                    runtime.unreachable_since_wall = now_wall
                runtime.last_failure_cause = caps.probe_failure
            return previous

    def seed_caps(self, worker_id: str, caps: SubgenCapabilities) -> None:
        with self._lock:
            self._runtime_locked(worker_id).caps = caps

    def drop(self, worker_id: str) -> None:
        with self._lock:
            self._runtimes.pop(worker_id, None)
