"""#229 / #674: background subgen identity watchdog, per worker.

Re-probes subgen capabilities every interval and watches for restart
signals (patch_rev change, version change, reachable flipping false→true
after being seen reachable). With the multi-worker pool (#674) the
watchdog probes EVERY enabled worker per cycle and keeps per-worker
restart detection, generations and a monotonic "gone" grace; a single
worker behaves exactly as before.

When a restart is detected:

  - Updates app_.state.subgen_caps to the fresh probe result
  - Stamps app_.state.subgen_restart_detected_at with the wall-clock time
  - Logs at WARNING so it's surfaced in operations logs
  - Calls the reconciliation hook (provided by app startup)

The reconciliation hook is decoupled so this module doesn't have to
know about scan_store / completion_watcher / coverage cache. Caller
passes a callable; we call it with (old_caps, new_caps, detected_at).

Restart detection is conservative: we only declare a restart when we
SEE the identity change. Subgen briefly unreachable does NOT count as
a restart — we just keep the old caps until reachability returns. Most
restarts produce a brief unreachable window followed by a new identity,
which trips the detection on the next successful probe.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from . import subgen_health
from .subgen_workers import PRIMARY_ID

if TYPE_CHECKING:
    from .subgen_generations import GenerationStore
    from .subgen_health import WorkerHealthBook, WorkerRuntime

log = logging.getLogger(__name__)


# Re-probe interval. 30s matches the dashboard cache cadence — most
# restarts that happen between user actions are caught within one cycle.
# Faster polls add noise; slower ones leave orphans in flight longer.
DEFAULT_INTERVAL_S = 30

# A single missed probe is a transient blip (DNS hiccup, brief network
# stall), NOT a restart. Require this many consecutive unreachable probes
# before treating an unreachable→reachable transition as a same-version
# bounce. Prevents false "subgen restarted / lost on restart" alarms.
_BOUNCE_MIN_UNREACHABLE = 2

# Default hand-off grace (#674): a worker unreachable for this many seconds
# (monotonic) after >= 2 failed probes is announced as "gone".
DEFAULT_GRACE_S = 300.0


def grace_from_env(environ=os.environ) -> float:
    """Read SUBGEN_HANDOFF_GRACE_S as a positive number of seconds (#674).

    Unset -> DEFAULT_GRACE_S. A non-number or a non-positive value -> the
    default plus a WARNING naming the variable.
    """
    raw = environ.get("SUBGEN_HANDOFF_GRACE_S")
    if raw is None:
        return DEFAULT_GRACE_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        log.warning("SUBGEN_HANDOFF_GRACE_S=%r is not a number; using %.0fs", raw, DEFAULT_GRACE_S)
        return DEFAULT_GRACE_S
    if not (value > 0):  # also rejects NaN
        log.warning("SUBGEN_HANDOFF_GRACE_S=%r must be > 0; using %.0fs", raw, DEFAULT_GRACE_S)
        return DEFAULT_GRACE_S
    return value


def _is_pool(target: Any) -> bool:
    """A target is a pool when its TYPE defines both probe_worker and enabled.

    Looking on the type (not the instance) keeps a MagicMock or a bare
    object with dynamically attached attributes a legacy single client.
    """
    t = type(target)
    return hasattr(t, "probe_worker") and hasattr(t, "enabled")


class SubgenWatchdog:
    """Owns the periodic re-probe loop. Lifecycle: start() / stop()."""

    def __init__(
        self,
        subgen=None,
        get_caps: Callable[[], Any] = None,
        set_caps: Callable[[Any], None] = None,
        on_restart: Callable[[Any, Any, float], Awaitable[None]] | None = None,
        interval_s: int = DEFAULT_INTERVAL_S,
        subgen_provider=None,
        book: WorkerHealthBook | None = None,
        generations: GenerationStore | None = None,
        on_worker_restart: Callable[[str, Any, Any, float], Awaitable[None]] | None = None,
        on_worker_gone: Callable[[str], Awaitable[None]] | None = None,
        grace_s: float = DEFAULT_GRACE_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        # Resolve subgen live so onboarding live-reload (which swaps and
        # closes the boot client) doesn't leave the watchdog probing a
        # dead client and pinning caps to 'unreachable'.
        self._subgen_provider = subgen_provider or (lambda: subgen)
        self._get_caps = get_caps
        self._set_caps = set_caps
        self._on_restart = on_restart
        self._interval_s = interval_s
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # #674 per-worker state: the watchdog's own book (used for legacy
        # single-client targets), generations, hooks and monotonic grace.
        self._book = book if book is not None else subgen_health.WorkerHealthBook()
        self._generations = generations
        self._on_worker_restart = on_worker_restart
        self._on_worker_gone = on_worker_gone
        self._grace_s = grace_s
        self._clock = clock
        # Monotonic start of each worker's current unreachable streak, and
        # whether the "gone" hook already fired for that streak (#674).
        self._streak_start: dict[str, float] = {}
        self._gone_fired: set[str] = set()
        # Last time we detected a restart. Surfaced via app state for
        # the UI ("Subgen restarted 4m ago — 12 items orphaned").
        self.last_restart_at: float | None = None
        self.last_restart_from: dict[str, Any] | None = None
        self.last_restart_to: dict[str, Any] | None = None

    @property
    def grace_s(self) -> float:
        return self._grace_s

    def outage(self) -> dict[str, Any] | None:
        """The current outage, or None. An outage is >= _BOUNCE_MIN_UNREACHABLE
        consecutive failed probes (a single miss is a blip) on EVERY target
        worker. `since` is the EARLIEST streak start; `cause` follows the
        worker whose streak started LATEST."""
        target = self._subgen
        if _is_pool(target):
            ids = [w.id for w in target.enabled()]
            book = target.health
        else:
            ids = [PRIMARY_ID]
            book = self._book
        if not ids:
            return None
        runtimes = [book.get(wid) for wid in ids]
        if any(rt.consecutive_unreachable < _BOUNCE_MIN_UNREACHABLE for rt in runtimes):
            return None
        walls = [rt.unreachable_since_wall for rt in runtimes]
        if any(wall is None for wall in walls):
            return None
        since = min(walls)
        latest = max(zip(walls, runtimes), key=lambda pair: pair[0])[1]
        return {
            "since": since,
            "seconds": max(0.0, time.time() - since),
            "consecutive": min(rt.consecutive_unreachable for rt in runtimes),
            "cause": latest.last_failure_cause or "transport",
        }

    @property
    def _subgen(self):
        """Current subgen client (resolved live for onboarding reload)."""
        return self._subgen_provider()

    def worker_state(self, worker_id: str) -> WorkerRuntime:
        """The live runtime record for `worker_id` in the current book."""
        target = self._subgen
        if _is_pool(target):
            return target.health.get(worker_id)
        return self._book.get(worker_id)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def run_once(self) -> None:
        """#252 run-now: perform exactly one probe cycle.

        A public alias for the cycle the loop already runs, so app.py can
        register a trigger without reaching into a private and so the button
        provably does the same work as the schedule.
        """
        await self._probe_once()

    async def _run(self) -> None:
        # Initial delay so we don't slam subgen the moment app starts —
        # the boot probe just happened. First check is one interval out.
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=self._interval_s)
            return  # stop() called during initial delay
        except TimeoutError:
            pass

        while not self._stop.is_set():
            try:
                await self._probe_once()
                _h = getattr(self, "_health", None)  # #157 supervision hook
                if _h:
                    _h.record_success("subgen-watchdog", expected_interval_s=self._interval_s)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _h = getattr(self, "_health", None)
                if _h:
                    _h.record_failure("subgen-watchdog", e, expected_interval_s=self._interval_s)
                log.warning("subgen watchdog: probe failed: %s", e)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval_s)
                return
            except TimeoutError:
                continue

    def _resolve(self):
        """Resolve the live target into (is_pool, target, ids, book, generations)."""
        target = self._subgen
        if _is_pool(target):
            ids = [w.id for w in target.enabled()]
            book = target.health
            generations = target.generations if target.generations is not None else self._generations
            return True, target, ids, book, generations
        return False, target, [PRIMARY_ID], self._book, self._generations

    def _snapshot(self, ids, book, single: bool):
        """Copy per-worker prev_consec and baseline caps BEFORE any probe."""
        snapshots: dict[str, tuple[int, Any]] = {}
        for wid in ids:
            rt = book.get(wid)
            prev_consec = rt.consecutive_unreachable
            if single:
                baseline = self._get_caps()
            else:
                baseline = rt.caps
                if wid == PRIMARY_ID and baseline is None:
                    baseline = self._get_caps()
            snapshots[wid] = (prev_consec, baseline)
        return snapshots

    def _bump(self, store: Any, worker_id: str) -> None:
        if store is None:
            return
        try:
            store.bump(worker_id)
        except Exception as e:  # noqa: BLE001 — generation writes are best-effort
            log.warning("subgen watchdog: generation bump failed for %s: %s", worker_id, e)

    async def _probe_target_worker(self, is_pool, target, wid, book, generations):
        if is_pool:
            # SubgenPool.probe_worker records the probe in the book and, when
            # unreachable, bumps the generation itself.
            return await target.probe_worker(wid)
        new = await target.probe_capabilities()
        book.record_probe(wid, new)
        if not getattr(new, "reachable", False):
            self._bump(generations, wid)
        return new

    async def _probe_once(self) -> None:
        is_pool, target, ids, book, generations = self._resolve()
        # Forget streak state of workers no longer probed (disabled or
        # removed), so a re-enabled worker starts a fresh grace period.
        for stale in set(self._streak_start) - set(ids):
            del self._streak_start[stale]
        self._gone_fired.intersection_update(ids)
        single = len(ids) == 1
        snapshots = self._snapshot(ids, book, single)
        reachable_flags: list[bool] = []

        async def run_worker(wid: str) -> None:
            prev_consec, baseline = snapshots[wid]
            new = await self._probe_target_worker(is_pool, target, wid, book, generations)
            reachable = bool(getattr(new, "reachable", False))
            reachable_flags.append(reachable)
            await self._evaluate_worker(
                wid,
                new,
                prev_consec=prev_consec,
                baseline=baseline,
                reachable=reachable,
                book=book,
                generations=generations,
                single=single,
            )

        results = await asyncio.gather(*(run_worker(wid) for wid in ids), return_exceptions=True)
        first_exc: BaseException | None = None
        for wid, res in zip(ids, results):
            if isinstance(res, BaseException):
                if first_exc is None:
                    first_exc = res
                log.warning("subgen watchdog: probe cycle for worker %s failed: %s", wid, res)
        if len(ids) > 1 and any(reachable_flags):
            self._set_caps(target.combined_caps())
        if first_exc is not None:
            raise first_exc

    async def _evaluate_worker(
        self,
        wid: str,
        new: Any,
        *,
        prev_consec: int,
        baseline: Any,
        reachable: bool,
        book: Any,
        generations: Any,
        single: bool,
    ) -> None:
        if not reachable:
            log.debug("subgen watchdog: worker %s not reachable on probe; keeping old caps", wid)
            if prev_consec == 0 or wid not in self._streak_start:
                # A new streak. The book is shared with the pool's other
                # probe paths (boot probe, onboarding reprobe), which can
                # record a success the watchdog never saw: re-arm "gone"
                # here as well as on the watchdog's own reachable probe.
                self._streak_start[wid] = self._clock()
                self._gone_fired.discard(wid)
            await self._maybe_fire_gone(wid, book)
            return

        # Reachable: whatever outage was running is over.
        self._streak_start.pop(wid, None)
        self._gone_fired.discard(wid)

        if baseline is None or not getattr(baseline, "reachable", False):
            # We didn't have a reachable baseline before — adopt the new
            # one but don't fire restart (this is initial reachability,
            # not a transition from one-running-version to another).
            if single:
                self._set_caps(new)
            log.info(
                "subgen watchdog: subgen %s reached %s; caps adopted",
                wid,
                getattr(new, "subarr_subgen_patch_rev", None) or getattr(new, "version", None),
            )
            return

        old_identity = self._identity(baseline)
        new_identity = self._identity(new)
        identity_changed = old_identity != new_identity
        # Only a SUSTAINED outage (>= threshold consecutive unreachable
        # probes) counts as a bounce. A single transient blip is ignored,
        # so we don't falsely declare a restart + orphan a healthy queue.
        observed_bounce = prev_consec >= _BOUNCE_MIN_UNREACHABLE

        if not identity_changed and not observed_bounce:
            # Same subgen still running, never lost reachability. Keep
            # the FRESH caps anyway in case capability flags toggled
            # (e.g. operator changed an env var and the new flag
            # advertises now).
            if single:
                self._set_caps(new)
            return

        # Restart detected for this worker.
        self._bump(generations, wid)
        at = time.time()
        if single:
            self._set_caps(new)
        reason = "identity change" if identity_changed else "unreachable→reachable bounce"
        log.warning(
            "subgen RESTART detected (%s) on worker %s: %s → %s. In-flight items "
            "submitted before this point may have evaporated from "
            "subgen's queue.",
            reason,
            wid,
            old_identity,
            new_identity,
        )
        if self._on_worker_restart is not None:
            try:
                await self._on_worker_restart(wid, baseline, new, at)
            except Exception as e:
                log.exception("subgen watchdog: on_worker_restart hook failed for %s: %s", wid, e)
        if wid == PRIMARY_ID:
            self.last_restart_at = at
            self.last_restart_from = old_identity
            self.last_restart_to = new_identity
            if self._on_restart is not None:
                try:
                    await self._on_restart(baseline, new, at)
                except Exception as e:
                    log.exception("subgen watchdog: on_restart hook failed: %s", e)

    async def _maybe_fire_gone(self, wid: str, book: Any) -> None:
        """Fire on_worker_gone at most once per unreachable streak (#674).

        Uses ONLY the injected monotonic clock, never time.time().
        """
        runtime = book.get(wid)
        if runtime.consecutive_unreachable < _BOUNCE_MIN_UNREACHABLE:
            return
        if wid in self._gone_fired:
            return
        start = self._streak_start.get(wid)
        if start is None:
            self._streak_start[wid] = self._clock()
            return
        if self._clock() - start < self._grace_s:
            return
        self._gone_fired.add(wid)
        if self._on_worker_gone is not None:
            try:
                await self._on_worker_gone(wid)
            except Exception as e:
                log.exception("subgen watchdog: on_worker_gone hook failed for %s: %s", wid, e)

    async def probe_worker_now(self, worker_id: str):
        """Probe one worker immediately and run its per-worker evaluation.

        Used when a worker is added or re-enabled: eligibility requires a
        successful probe rather than waiting one interval (#674).
        """
        is_pool, target, ids, book, generations = self._resolve()
        if is_pool:
            target.worker(worker_id)  # raises KeyError for an unknown id
        elif worker_id != PRIMARY_ID:
            raise KeyError(worker_id)
        single = len(ids) == 1
        snapshot = self._snapshot([worker_id], book, single)[worker_id]
        prev_consec, baseline = snapshot
        new = await self._probe_target_worker(is_pool, target, worker_id, book, generations)
        reachable = bool(getattr(new, "reachable", False))
        await self._evaluate_worker(
            worker_id,
            new,
            prev_consec=prev_consec,
            baseline=baseline,
            reachable=reachable,
            book=book,
            generations=generations,
            single=single,
        )
        if is_pool and len(ids) > 1 and reachable:
            self._set_caps(target.combined_caps())
        return new

    @staticmethod
    def _identity(caps) -> dict[str, Any]:
        """The tuple we use to spot a restart. Patch revision is the
        strongest signal (changes per release); falling back to upstream
        version handles vanilla subgen. Reachable presence is implicit -
        we only call this on reachable probes."""
        return {
            "patch_rev": getattr(caps, "subarr_subgen_patch_rev", None),
            "version": getattr(caps, "version", None),
        }
