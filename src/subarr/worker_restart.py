"""#674: per-worker restart reconcile and gone-worker hand-off.

The watchdog reports a detected restart per worker through
`reconcile_worker_restart` and a worker that has been unreachable past the
grace through `hand_off_gone_worker`. With a multi-worker pool, a restarted
worker's SUBMITTED jobs are resolved by the hand-off coordinator (or dropped
when LOST) before its scan results are marked orphaned; with one worker (or a
non-pool-aware subgen object) both functions keep the pre-#674 behaviour.
"""

from __future__ import annotations

import logging
import os

from . import paths, subgen_handoff, subgen_pool

log = logging.getLogger(__name__)


def _is_multi(subgen) -> bool:
    """A pool-aware subgen with more than one enabled worker (same shape as
    the feeder's pool-aware test, plus `multi()`)."""
    return hasattr(subgen, "workers") and hasattr(subgen, "multi") and bool(subgen.multi())


async def reconcile_worker_restart(
    *,
    worker_id: str,
    detected_at: float,
    subgen,
    scans,
    provenance,
    pending,
    coordinator,
) -> int:
    """Reconcile in-flight work after `worker_id` was detected restarting.

    Returns the count from `scans.mark_orphaned_before`. Never raises: any
    unexpected error is logged and 0 is returned.
    """
    try:
        if _is_multi(subgen):
            # #674: multi-worker. Resolve this worker's lost submitted jobs first,
            # then orphan its remaining ok results; handed-off results already have
            # status handed_off and so are not orphaned.
            completed = provenance.completed_paths_since(detected_at - 86400)
            listed: set[str] = set()
            queue_read_ok = True
            try:
                q = await subgen.queue(worker_id)
                if isinstance(q, dict):
                    for t in (q.get("processing") or []) + (q.get("queued") or []):
                        if isinstance(t, dict) and t.get("path"):
                            listed.add(t["path"])
                else:
                    queue_read_ok = False
            except Exception as e:  # noqa: BLE001 — unreadable: the submitted jobs are left for the feeder
                queue_read_ok = False
                log.debug("orphan reconcile: subgen queue fetch failed for worker %s: %s", worker_id, e)
            live_basenames = {os.path.basename(p) for p in listed}

            completed_paths = set(completed)
            if not queue_read_ok:
                submitted = pending.submitted_for_worker(worker_id)
                for job in submitted:
                    completed_paths.add(job.canonical_path)
                log.warning(
                    "subgen restart reconciliation for worker %s: queue unreadable, %d submitted "
                    "job(s) left for the feeder",
                    worker_id,
                    len(submitted),
                )
            else:
                worker = None
                for w in subgen.workers:
                    if w.id == worker_id:
                        worker = w
                        break
                if worker is not None and coordinator is not None:
                    for job in pending.submitted_for_worker(worker_id):
                        try:
                            mapped = paths.canonical_to_subgen_batch(job.canonical_path, worker)
                        except ValueError:
                            mapped = None
                        if mapped is not None and mapped in listed:
                            continue  # restart blip: the job is still listed
                        try:
                            decision = await coordinator.resolve_loss(job)
                        except Exception as exc:  # noqa: BLE001 — one job must not stop reconcile
                            log.warning(
                                "restart reconcile: resolve_loss failed for job %s on worker %s: %s",
                                job.id,
                                worker_id,
                                exc,
                            )
                            completed_paths.add(job.canonical_path)
                            continue
                        if decision == subgen_handoff.FINISHED:
                            pending.remove_submitted(job.id, owner=worker_id)
                            completed_paths.add(job.canonical_path)
                        elif decision == subgen_handoff.LOST:
                            pending.remove_submitted(job.id, owner=worker_id)

            n = scans.mark_orphaned_before(
                detected_at,
                completed_paths=completed_paths,
                live_basenames=live_basenames,
                only_worker=worker_id,
            )
            log.warning(
                "subgen restart reconciliation for worker %s: %d in-flight scan_store "
                "entries marked ORPHANED (provenance confirms %d completed "
                "in last 24h, preserved as ok)",
                worker_id,
                n,
                len(completed),
            )
            return n

        if subgen_pool.is_multi_pool(subgen):
            completed = provenance.completed_paths_since(detected_at - 86400)
            listed: set[str] = set()
            try:
                q = await subgen.queue(worker_id)
                if isinstance(q, dict):
                    for t in (q.get("processing") or []) + (q.get("queued") or []):
                        if isinstance(t, dict) and t.get("path"):
                            listed.add(t["path"])
            except Exception as e:  # noqa: BLE001 — an unreadable restart is still evidence of loss
                log.debug("orphan reconcile: subgen queue fetch failed for worker %s: %s", worker_id, e)
            live_basenames = {os.path.basename(p) for p in listed}
            n = scans.mark_orphaned_before(
                detected_at,
                completed_paths=completed,
                live_basenames=live_basenames,
                only_worker=worker_id,
            )
            log.warning(
                "subgen restart reconciliation for worker %s: %d in-flight scan_store "
                "entries marked ORPHANED (provenance confirms %d completed "
                "in last 24h, preserved as ok)",
                worker_id,
                n,
                len(completed),
            )
            return n

        # #674 D3: with one worker (or a non-pool-aware subgen object) this
        # is exactly the pre-#674 reconciliation body.
        completed = provenance.completed_paths_since(detected_at - 86400)
        live_basenames: set[str] = set()
        try:
            q = await subgen.queue()
            for t in (q.get("processing") or []) + (q.get("queued") or []):
                if isinstance(t, dict) and t.get("path"):
                    live_basenames.add(os.path.basename(t["path"]))
        except Exception as e:  # noqa: BLE001 — a failed queue read is evidence-poor, not fatal
            log.debug("orphan reconcile: subgen queue fetch failed: %s", e)
        n = scans.mark_orphaned_before(
            detected_at,
            completed_paths=completed,
            live_basenames=live_basenames,
        )
        log.warning(
            "subgen restart reconciliation: %d in-flight scan_store "
            "entries marked ORPHANED (provenance confirms %d completed "
            "in last 24h, preserved as ok)",
            n,
            len(completed),
        )
        return n
    except Exception as e:
        log.error("subgen restart reconciliation failed: %s", e, exc_info=True)  # noqa: G201
        return 0


async def hand_off_gone_worker(*, worker_id: str, subgen, coordinator) -> int:
    """Hand off (or hold) the jobs of a worker unreachable past the grace.

    No-op returning 0 for single-worker / non-pool-aware targets or when no
    coordinator is wired. Never raises.
    """
    try:
        if coordinator is None or not _is_multi(subgen):
            return 0
        return await coordinator.worker_gone(worker_id)
    except Exception as e:
        log.error("subgen gone-worker hand-off failed for %s: %s", worker_id, e, exc_info=True)  # noqa: G201
        return 0
