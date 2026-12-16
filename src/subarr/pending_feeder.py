"""#66/#116 slice 2: the pending-queue feeder.

Drains subarr's pending_queue into subgen one job at a time, keeping subgen at a
target depth. This is what turns the dormant store (slice 1) into the queue
authority: instead of flooding subgen, subarr holds the backlog (reorderable,
pausable) and feeds it in only as subgen frees up.

subgen's queue is treated as SHARED:
- depth is measured on subgen's TOTAL (queued + processing, foreign items
  included) — if another producer fills subgen, we back off.
- before submitting we dedup against what's already in subgen's queue (a foreign
  producer may have grabbed the same file) → adopt-as-submitted, never double.

Submission goes through an injected `submit_job` callable (in production: create
a 1-path scan + scan_runner.start, so all existing provenance/completion
plumbing applies). The feeder marks the job `submitted` on success; the existing
completion_watcher reconciles completion by canonical_path as it does today.

Supervised via #157: the loop reports per-tick success/failure to task_health
("queue-feeder"). subgen being unreachable is a soft skip, not a feeder failure.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Callable
from typing import Any

from . import paths, subgen_handoff, subgen_workers
from .pending_queue import (
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    PendingJob,
    PendingQueueStore,
)
from .subgen_capacity import subgen_capacity_free
from .subgen_client import SubgenUnavailable
from .subgen_generations import GenerationStore
from .subgen_workers import owner_worker_id, storage_worker_id

log = logging.getLogger(__name__)

FEEDER_INTERVAL_S = 5.0
DEFAULT_TARGET_DEPTH = 2
FEED_PAGE_SIZE = 64
# How long a just-submitted job reserves a depth slot while subgen hasn't yet
# surfaced it in /queue. subgen's /batch is async (it scans the folder before
# the job appears), so without this reservation the feeder re-fills the same
# slot every tick and overshoots the target depth. The slot is released as soon
# as the job appears in subgen's queue, or after this grace window (covers a
# very short job that completed before it ever showed up).
INFLIGHT_GRACE_S = 30.0

# #336: how long a SUBMITTED row that subgen no longer reports must have been
# submitted before we resolve (drop) it as orphaned. 2x the inflight grace so a
# job subgen is merely slow to surface isn't dropped prematurely.
ORPHAN_GRACE_S = 60.0


def _subgen_paths(q: dict) -> set[str]:
    """The set of subgen-space paths currently queued/processing (same shape
    the completion_watcher matches on: list of {'path': ...} dicts)."""
    out: set[str] = set()
    for t in (q.get("queued") or []) + (q.get("processing") or []):
        if isinstance(t, dict) and t.get("path"):
            out.add(t["path"])
    return out


def _effective_depth(q: dict) -> int:
    queued = q.get("queued_count")
    processing = q.get("processing_count")
    if isinstance(queued, int) and isinstance(processing, int):
        return queued + processing
    return len(q.get("queued") or []) + len(q.get("processing") or [])


def _processing_count(q: dict) -> int:
    p = q.get("processing_count")
    return p if isinstance(p, int) else len(q.get("processing") or [])


def _is_pool_aware(subgen: Any) -> bool:
    """#674 D11: a pool-aware subgen exposes queue_all() and workers."""
    return hasattr(subgen, "queue_all") and hasattr(subgen, "workers")


def _to_subgen_path(canonical: str, worker: Any) -> str:
    """Translate a canonical path into a worker's subgen space.

    A non-pool-aware object has no Worker (worker None) and uses the legacy
    one-argument mapping.
    """
    if worker is None:
        return paths.canonical_to_subgen_batch(canonical)
    return paths.canonical_to_subgen_batch(canonical, worker)


def _iter_pending_pages(store: PendingQueueStore):
    after = None
    while True:
        page = store.pending_page(after, FEED_PAGE_SIZE)
        yield from page
        if len(page) < FEED_PAGE_SIZE:
            return
        after = store.page_key(page[-1])


class PendingQueueFeeder:
    def __init__(
        self,
        *,
        store: PendingQueueStore,
        subgen_provider,
        submit_job,
        target_depth_provider=lambda: DEFAULT_TARGET_DEPTH,
        paused_provider=lambda: False,
        caps_provider=lambda: None,
        arena_inflight_provider=lambda: 0,
        interval_s: float = FEEDER_INTERVAL_S,
        worker_caps_provider: Callable[[str], Any] | None = None,
        adopt_recorder: Callable[[PendingJob, str], None] | None = None,
        generations: GenerationStore | None = None,
        handoff_coordinator=None,
        worker_control=None,
    ):
        self._store = store
        self._subgen_provider = subgen_provider
        self._submit_job = submit_job  # async (job) -> None; raises on failure
        self._target_depth = target_depth_provider
        self._paused = paused_provider
        self._caps = caps_provider
        self._arena_inflight = arena_inflight_provider
        self._interval_s = interval_s
        self._worker_caps_provider = worker_caps_provider
        self._adopt_recorder = adopt_recorder
        self._generations = generations
        self._handoff_coordinator = handoff_coordinator
        self._worker_control = worker_control
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # #169: set by kick() to wake the loop for an immediate tick (a manual
        # submit / requeue just enqueued) instead of waiting out interval_s.
        self._wake = asyncio.Event()
        self._health = None  # set by app lifespan (#157)
        # #674: subgen-space paths submitted but not yet surfaced in that
        # worker's /queue, keyed (owner worker id, subgen-space path) ->
        # monotonic submit time. Counted toward that worker's effective depth so
        # we don't re-fill a slot subgen hasn't reported yet.
        self._inflight: dict[tuple[str, str], float] = {}
        # #674 / #679: (listing worker id, subgen-space path) pairs for which a
        # duplicate cancel was already attempted. Never retried.
        self._cancel_tried: set[tuple[str, str]] = set()

    @property
    def _subgen(self):
        return self._subgen_provider()

    # ── lifecycle ───────────────────────────────────────────────────

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="subarr-queue-feeder")

    def kick(self) -> None:
        """Wake the feeder for an immediate tick instead of waiting up to
        interval_s. Called when a producer enqueues urgent work (manual submit /
        requeue, #169) so it starts as soon as there's a depth slot — manual is
        the top priority bucket, so it's fed first."""
        self._wake.set()

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()  # break the interval wait so the loop notices stop now
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _loop(self) -> None:
        log.info("queue feeder started (interval=%ss)", self._interval_s)
        while not self._stop.is_set():
            # Clear BEFORE the tick so a kick() arriving mid-tick still triggers
            # the next iteration (no missed wake).
            self._wake.clear()
            try:
                await self.tick()
                _h = getattr(self, "_health", None)
                if _h:
                    _h.record_success("queue-feeder", expected_interval_s=self._interval_s)
            except Exception as e:  # noqa: BLE001
                _h = getattr(self, "_health", None)
                if _h:
                    _h.record_failure("queue-feeder", e, expected_interval_s=self._interval_s)
                log.exception("queue feeder tick failed: %s", e)
            if self._stop.is_set():
                break
            # Sleep until interval_s elapses OR kick() wakes us early.
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval_s)
            except asyncio.TimeoutError:
                pass
        log.info("queue feeder stopped")

    def release_inflight(self, canonical_path: str, worker_id: str | None = None) -> None:
        """[#468] Drop a path's depth reservation immediately.

        This is the half that actually recovers the GPU. Removing the pending
        row is not enough: a submitted job holds a slot until it surfaces in
        subgen's queue or INFLIGHT_GRACE_S (30s) expires, and a SKIPPED file
        never surfaces, so without this the feeder still cannot refill the slot
        for the full grace window.

        #674: reservations are keyed (owner worker, subgen path). No worker_id
        releases the canonical on EVERY worker using each worker's own path
        mapping; a worker that does not mount its library simply has nothing to
        release there. A worker_id (owner form) releases only that worker.
        """
        provider = getattr(self, "_subgen_provider", None)
        subgen = None
        if provider is not None:
            try:
                subgen = provider()
            except Exception:  # noqa: BLE001 — best-effort cleanup
                subgen = None
        pool_aware = subgen is not None and _is_pool_aware(subgen)
        workers = list(subgen.workers) if pool_aware else []

        if worker_id is not None:
            worker = next((w for w in workers if w.id == worker_id), None)
            try:
                sg = _to_subgen_path(canonical_path, worker)
            except paths.PathOutsideRootError:
                return
            self._inflight.pop((worker_id, sg), None)
            return

        targets = [(w.id, w) for w in workers] if workers else [("primary", None)]
        for wid, worker in targets:
            try:
                sg = _to_subgen_path(canonical_path, worker)
            except paths.PathOutsideRootError:
                continue
            self._inflight.pop((wid, sg), None)
            # Legacy pre-#674 flat subgen-path keys (tests construct these).
            self._inflight.pop(sg, None)

    def _generation(self, worker_id: str) -> int | None:
        """#674: the worker's generation, or None if no store / read fails."""
        if self._generations is None:
            return None
        try:
            return self._generations.get(worker_id)
        except Exception as exc:  # noqa: BLE001 — generation reads are best-effort
            log.warning("queue feeder: generation read failed for worker %s: %s", worker_id, exc)
            return None

    # ── one tick (public for tests) ─────────────────────────────────

    async def _reconcile_duplicates(
        self,
        subgen: Any,
        readable: dict[str, dict],
        paths_by_worker: dict[str, set[str]],
        worker_by_id: dict[str, Any],
    ) -> None:
        """#674 / #679: reconcile a returning worker's queue with active rows.

        When a worker goes offline its jobs are handed off or held, then it may
        come back still listing a job. For each readable worker W and each
        active (pending or submitted) row it lists:
        (a) pending row handed off from W or held for W -> W keeps it: re-adopt
            it as submitted to W (no cancel, no depth change);
        (b) submitted row owned by another worker and handed off from W ->
            cancel W's stale copy once when W supports queue/cancel;
        (c) anything else -> leave alone.
        """
        active = self._store.reconcile_candidates()
        handled: set[str] = set()
        for w in readable:
            worker = worker_by_id[w]
            listed = paths_by_worker[w]
            for row in active:
                if row.id in handled:
                    continue
                try:
                    sg = _to_subgen_path(row.canonical_path, worker)
                except paths.PathOutsideRootError:
                    continue  # W cannot list this path
                if sg not in listed:
                    continue

                held_for_w = row.worker_id is not None and owner_worker_id(row.worker_id) == w
                if row.status == STATUS_PENDING and (row.handed_off_from == w or held_for_w):
                    self._store.mark_submitted(
                        row.id,
                        worker_id=storage_worker_id(w),
                        generation=self._generation(w),
                    )
                    self._inflight.pop((w, sg), None)
                    if self._adopt_recorder is not None:
                        try:
                            self._adopt_recorder(row, w)
                        except Exception as exc:  # noqa: BLE001 — adopt must not break tick
                            log.debug(
                                "queue feeder: adopt recorder failed for %s on %s: %s",
                                row.canonical_path,
                                w,
                                exc,
                            )
                    handled.add(row.id)
                elif (
                    row.status == STATUS_SUBMITTED
                    and row.handed_off_from == w
                    and owner_worker_id(row.worker_id) != w
                ):
                    # Only the ORIGINAL worker's stale copy is cancelled: a job
                    # some other producer (Bazarr, Plex) queued on W for the same
                    # file is not ours to cancel.
                    key = (w, sg)
                    if key in self._cancel_tried:
                        continue
                    # Mark tried FIRST: a refused/failed cancel is never retried.
                    self._cancel_tried.add(key)
                    handled.add(row.id)
                    if self._worker_caps_provider is not None:
                        caps = self._worker_caps_provider(w)
                    else:
                        caps = subgen.caps(w)
                    if not getattr(caps, "queue_cancel", False):
                        log.debug(
                            "queue feeder: worker %s cannot cancel duplicate %s (no queue_cancel)",
                            w,
                            sg,
                        )
                        continue
                    try:
                        resp = await subgen.queue_cancel(sg, worker_id=w)
                        if isinstance(resp, dict):
                            log.info(
                                "queue feeder: cancel duplicate %s on worker %s: cancelled=%s reason=%s",
                                sg,
                                w,
                                bool(resp.get("cancelled")),
                                resp.get("reason"),
                            )
                        else:
                            log.info(
                                "queue feeder: cancel duplicate %s on worker %s: response=%r",
                                sg,
                                w,
                                resp,
                            )
                    except Exception as exc:  # noqa: BLE001 — cancel is best-effort
                        log.warning(
                            "queue feeder: cancel duplicate %s on worker %s failed: %s",
                            sg,
                            w,
                            exc,
                        )

    def _any_draining(self) -> bool:
        """#674: True when a multi-worker pool has a worker in state draining."""
        subgen = self._subgen
        if self._worker_control is None or subgen is None or not _is_pool_aware(subgen):
            return False
        try:
            if not subgen.multi():
                return False
            return any(getattr(w, "state", None) == "draining" for w in subgen.workers)
        except Exception:  # noqa: BLE001 — unknown means keep the tick (it reads the queue)
            return True

    async def tick(self) -> int:
        """Submit pending jobs until subgen reaches target depth. Returns the
        number submitted this tick."""
        if self._paused():
            return 0
        # #698: with no pending or submitted row and no in-flight reservation, a queue
        # reading could change nothing, so do not ask subgen for one (it logs a line per
        # request).
        # #674: a draining worker still needs its drain tick, which reads the queue,
        # even after its last job left the store through the watcher or a webhook.
        if not self._store.has_active() and not self._inflight and not self._any_draining():
            return 0
        subgen = self._subgen
        if subgen is None:
            return 0

        pool_aware = _is_pool_aware(subgen)
        multi = bool(subgen.multi()) if pool_aware else False

        if pool_aware:
            try:
                results = await subgen.queue_all(skip_unreachable=multi)
            except Exception as e:  # noqa: BLE001 — subgen down → soft skip
                log.debug("queue feeder: subgen queue unreadable, skipping tick: %s", e)
                return 0
            readable: dict[str, dict] = {}
            for entry in results:
                if entry.error is None and isinstance(entry.queue, dict):
                    readable[entry.worker_id] = entry.queue
        else:
            try:
                q = await subgen.queue()
            except (SubgenUnavailable, Exception) as e:  # noqa: BLE001
                # subgen down / queue unreadable → soft skip; the feeder loop
                # itself is healthy. Try again next tick.
                log.debug("queue feeder: subgen queue unreadable, skipping tick: %s", e)
                return 0
            readable = {"primary": q}

        if not readable:
            return 0

        if pool_aware:
            worker_by_id: dict[str, Any] = {w.id: w for w in subgen.workers}
        else:
            worker_by_id = {"primary": None}

        one_worker = not multi
        paths_by_worker = {w: _subgen_paths(q) for w, q in readable.items()}

        # #336: every tick, RESOLVE (drop) SUBMITTED rows that subgen no longer
        # has and that are past the surface grace. A submitted job leaves
        # subgen's queue when it's transcribed, SKIPPED (sub already exists /
        # file gone), or lost on restart — in every case the scan already
        # recorded the outcome, so the pending row has done its job and should
        # be dropped. With one worker (or a non-pool-aware object) this is
        # exactly today's sweep and log line.
        if one_worker:
            only_worker = next(iter(readable))
            if pool_aware and only_worker != "primary":
                worker = worker_by_id[only_worker]

                def skip(job: PendingJob, _w: str = only_worker) -> bool:
                    return subgen_workers.owner_worker_id(job.worker_id) == _w

                n_resolved = self._store.resolve_orphaned_submitted(
                    paths_by_worker[only_worker],
                    older_than_s=ORPHAN_GRACE_S,
                    worker=worker,
                )
                n_resolved += self._store.resolve_orphaned_submitted(
                    paths_by_worker[only_worker],
                    older_than_s=ORPHAN_GRACE_S,
                    skip=skip,
                )
            else:
                n_resolved = self._store.resolve_orphaned_submitted(
                    paths_by_worker[only_worker], older_than_s=ORPHAN_GRACE_S
                )
            if n_resolved:
                log.info(
                    "queue-feeder: resolved %d orphaned SUBMITTED job(s) subgen no longer has",
                    n_resolved,
                )
        else:
            # #674: per-worker orphan sweep. A union sweep would drop rows
            # owned by an unreadable worker, so only readable workers are
            # swept, in `readable` order. Arbitrated rows (generation moved on
            # while submitted) are handed to the coordinator instead of being
            # dropped here.
            for w in list(readable):
                try:
                    worker = worker_by_id[w]
                    skip = None
                    arbitrated: list[PendingJob] = []
                    if self._handoff_coordinator is not None and self._generations is not None:

                        def skip(
                            job: PendingJob,
                            _w: str = w,
                            _jobs: list[PendingJob] = arbitrated,
                        ) -> bool:
                            if subgen_handoff.is_arbitrated(
                                subgen,
                                _w,
                                job.submitted_generation,
                                self._generations,
                            ) and not subgen_handoff.is_folder_job(job.canonical_path):
                                _jobs.append(job)
                                return True
                            return False

                    n = self._store.resolve_orphaned_submitted(
                        paths_by_worker[w],
                        older_than_s=ORPHAN_GRACE_S,
                        worker=worker,
                        skip=skip,
                    )
                    if n:
                        log.info(
                            "queue-feeder: resolved %d orphaned SUBMITTED job(s) worker %s no longer has",
                            n,
                            w,
                        )
                    if skip is not None:
                        for job in arbitrated:
                            try:
                                decision = await self._handoff_coordinator.resolve_loss(job)
                            except Exception as exc:  # noqa: BLE001 — one job must not stop the sweep
                                log.warning(
                                    "queue-feeder: resolve_loss failed for job %s on worker %s: %s",
                                    job.id,
                                    w,
                                    exc,
                                )
                                continue
                            if decision == subgen_handoff.FINISHED:
                                if self._store.remove_submitted(job.id, owner=w):
                                    log.info(
                                        "queue-feeder: job %s finished on worker %s (subtitle on disk), row dropped",
                                        job.id,
                                        w,
                                    )
                            elif decision == subgen_handoff.LOST and self._store.remove_submitted(
                                job.id, owner=w
                            ):
                                log.info(
                                    "queue-feeder: dropped lost job %s for worker %s",
                                    job.id,
                                    w,
                                )
                except Exception as exc:  # noqa: BLE001 — one worker must not stop the tick
                    log.warning("queue-feeder: orphan sweep failed for worker %s: %s", w, exc)
                    continue

        if multi and self._worker_control is not None:
            try:
                changed = await self._worker_control.drain_tick(readable)
            except Exception as exc:  # noqa: BLE001 — drain must not stop the tick
                log.warning("queue feeder: drain tick failed: %s", exc)
            else:
                if changed is True:
                    return 0

        now = time.monotonic()
        # Release in-flight reservations that have surfaced in their worker's
        # queue (handed off to _effective_depth) or aged past the grace window.
        # A reservation for a worker whose queue was not readable this tick is
        # kept unchanged; its age applies again when that worker is next read.
        pruned: dict[tuple[str, str], float] = {}
        for key, t in self._inflight.items():
            if isinstance(key, tuple) and len(key) == 2:
                w, p = key
            else:
                w, p = "primary", key  # legacy flat path-only reservation
            if w not in readable:
                pruned[(w, p)] = t
                continue
            if p in paths_by_worker[w]:
                continue
            if (now - t) >= INFLIGHT_GRACE_S:
                continue
            pruned[(w, p)] = t
        self._inflight = pruned

        # #674 / #679: only a multi-worker pool reconciles a returning worker's
        # stale queue entries. Before the pending snapshot so a row re-adopted
        # here is already submitted when the walk starts. Best-effort: an error
        # must never stop the tick.
        if pool_aware and multi:
            try:
                await self._reconcile_duplicates(subgen, readable, paths_by_worker, worker_by_id)
            except Exception as exc:  # noqa: BLE001 — reconciliation must not break tick
                log.warning("queue feeder: duplicate reconciliation failed: %s", exc)

        # #674: a lazy keyset walk in feeder order (priority DESC, position ASC,
        # created_at ASC, id ASC), FEED_PAGE_SIZE rows per read; each key is
        # strictly after the last, so a tick always terminates. Each row is
        # re-read before it is acted on (see below).
        jobs = _iter_pending_pages(self._store)

        reservations: dict[str, int] = {w: 0 for w in readable}
        for w, _p in self._inflight:
            if w in reservations:
                reservations[w] += 1

        base_depth = {w: _effective_depth(q) for w, q in readable.items()}
        base_processing = {w: _processing_count(q) for w, q in readable.items()}
        effective = {w: base_depth[w] + reservations[w] for w in readable}
        target = max(0, int(self._target_depth()))

        n_by_worker: dict[str, int | None] = {}
        if one_worker:
            only_worker = next(iter(readable))
            caps = self._caps()
            n_by_worker[only_worker] = getattr(caps, "concurrent_transcriptions", None) if caps else None
        else:
            for w in readable:
                if self._worker_caps_provider is not None:
                    caps_w = self._worker_caps_provider(w)
                elif pool_aware:
                    caps_w = subgen.caps(w)
                else:
                    caps_w = None
                n_by_worker[w] = getattr(caps_w, "concurrent_transcriptions", None) if caps_w else None

        if one_worker:
            arena_worker_id: str | None = next(iter(readable))
        elif pool_aware:
            eligible = subgen.eligible_workers()
            arena_worker_id = eligible[0].id if eligible else None
        else:
            arena_worker_id = None
        arena_total = self._arena_inflight() if arena_worker_id is not None else 0
        arena_by_worker = {w: (arena_total if w == arena_worker_id else 0) for w in readable}

        def has_room(w: str) -> bool:
            return effective[w] < target and subgen_capacity_free(
                processing_count=base_processing[w] + reservations[w],
                arena_in_flight=arena_by_worker[w],
                n=n_by_worker[w],
            )

        def eligible_single(worker: Any, job: PendingJob) -> bool:
            return (
                worker is not None
                and worker.id in readable
                and worker.state == "active"
                and paths.worker_mounts(worker, job.canonical_path)
                and (not multi or subgen.health.is_eligible(worker.id))
            )

        def unassigned_candidates(job: PendingJob) -> list[str]:
            if one_worker:
                only = next(iter(readable))
                worker = worker_by_id.get(only)
                return [only] if eligible_single(worker, job) else []
            return [w.id for w in subgen.eligible_workers(job.canonical_path) if w.id in readable]

        def candidate_ids(job: PendingJob) -> list[str]:
            if not pool_aware:
                return ["primary"]
            if job.worker_id is not None:
                held_owner = owner_worker_id(job.worker_id)
                if held_owner not in worker_by_id:
                    # Held for a removed worker: treat as unassigned without
                    # rewriting the row just because the worker is gone.
                    return unassigned_candidates(job)
                worker = worker_by_id[held_owner]
                return [held_owner] if eligible_single(worker, job) else []
            return unassigned_candidates(job)

        submitted = 0
        for job in jobs:
            if not any(has_room(w) for w in readable):
                break
            # The walk awaits each submit, so a row may have been removed,
            # submitted or re-held since the snapshot: act only on its current
            # state, as today's per-job next_pending() read did.
            current = self._store.get(job.id)
            if current is None or current.status != STATUS_PENDING:
                continue
            job = current
            candidates = candidate_ids(job)
            if not candidates:
                continue
            chosen_id = candidates[0]
            if not has_room(chosen_id):
                # Phase 1: no spill to another worker.
                continue

            # Adopt: the job is already in some readable worker's queue. The
            # listing worker wins even when it is not the chosen one.
            adopted = False
            for r in readable:
                worker_r = worker_by_id.get(r)
                try:
                    sg = _to_subgen_path(job.canonical_path, worker_r)
                except paths.PathOutsideRootError:
                    continue  # worker cannot mount/list this path
                if sg not in paths_by_worker[r]:
                    continue
                self._store.mark_submitted(
                    job.id,
                    worker_id=storage_worker_id(r),
                    generation=self._generation(r),
                )
                if self._inflight.pop((r, sg), None) is not None and reservations[r] > 0:
                    reservations[r] -= 1
                paths_by_worker[r].discard(sg)
                effective[r] += 1
                if self._adopt_recorder is not None:
                    try:
                        self._adopt_recorder(job, r)
                    except Exception as exc:  # noqa: BLE001 — adopt must not break tick
                        log.debug(
                            "queue feeder: adopt recorder failed for %s on %s: %s",
                            job.canonical_path,
                            r,
                            exc,
                        )
                submitted += 1
                adopted = True
                break
            if adopted:
                continue

            chosen_worker = worker_by_id.get(chosen_id)
            try:
                sg_chosen = _to_subgen_path(job.canonical_path, chosen_worker)
            except paths.PathOutsideRootError:
                continue
            try:
                await self._submit_job(dataclasses.replace(job, worker_id=storage_worker_id(chosen_id)))
            except Exception as e:  # noqa: BLE001 — one bad job mustn't stall the queue
                log.warning("queue feeder: submit failed for %s: %s", job.canonical_path, e)
                self._store.set_status(job.id, STATUS_ERROR, error=str(e)[:500])
                continue  # don't consume a depth slot; move to the next job
            self._store.mark_submitted(
                job.id,
                worker_id=storage_worker_id(chosen_id),
                generation=self._generation(chosen_id),
            )
            self._inflight[(chosen_id, sg_chosen)] = now  # reserve the slot
            reservations[chosen_id] += 1
            effective[chosen_id] += 1
            submitted += 1
        return submitted
