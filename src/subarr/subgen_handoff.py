"""#674 / #679: arbiter for a lost subgen worker job, and the one-transaction
hand-off / hold / loss.

When a worker goes away with jobs still marked submitted, the coordinator
decides per job (from the worker's state and offline policy, bounded by the
hand-off count) whether to hand the job back to the queue, hold it for that
worker, or drop it as lost (a job with its subtitle already on disk is
FINISHED and left untouched). A hand-off or hold also closes the job's open
provenance row and marks its scan result ``handed_off``, all in ONE SQLite
transaction. A LOST decision likewise drops the pending row, closes the open
provenance rows as ``no_output`` and marks the scan results ``orphaned``, all
in ONE transaction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import paths, pending_queue, provenance, scan_store, subgen_workers

if TYPE_CHECKING:
    from .pending_queue import PendingJob

log = logging.getLogger(__name__)

LOST = "lost"
HAND_OFF = "hand_off"
HOLD = "hold"
FINISHED = "finished"

_OUTCOME_HANDED_OFF = "handed_off"
_PATH_STATUS_OK = "ok"
_PATH_STATUS_HANDED_OFF = "handed_off"


def decide_loss(*, state: str, offline_policy: str, handoff_count: int) -> str:
    """The arbiter's decision table, first matching row wins.

    Unknown states behave as "active"; unknown policies as "hand_off".
    """
    eff_state = state if state in ("active", "paused", "draining", "disabled") else "active"
    eff_policy = offline_policy if offline_policy in ("hand_off", "keep") else "hand_off"
    if eff_state == "paused":
        return HOLD
    if eff_state == "active" and eff_policy == "keep":
        return HOLD
    if eff_state == "active" and handoff_count == 0:
        return HAND_OFF
    if eff_state in ("draining", "disabled") and handoff_count == 0:
        return HAND_OFF
    return LOST


def is_arbitrated(pool, owner_worker_id: str, submitted_generation: int | None, generations) -> bool:
    """Whether a submitted job's generation is stale under a multi-worker pool.

    With one enabled worker the arbiter never acts (D3).
    """
    if not pool.multi():
        return False
    if submitted_generation is None:
        return False
    return generations.get(owner_worker_id) != submitted_generation


def is_folder_job(canonical: str) -> bool:
    """Whether a canonical path names a directory (or cannot be resolved)."""
    try:
        return paths.canonical_to_fs(canonical).is_dir()
    except (OSError, ValueError):
        return False


def has_output_on_disk(canonical_path: str, since: float | None) -> bool:
    from .completion_watcher import _fresh_names, choose_srt_sidecar

    try:
        full = paths.canonical_to_fs(canonical_path)
        if not full.exists():
            return False
        names = paths.srt_sidecar_names(full.parent, full.stem)
        if since is None:
            return choose_srt_sidecar(full.stem, names) is not None
        fresh = _fresh_names(full.parent, names, since)
        chosen = choose_srt_sidecar(full.stem, names, fresh=fresh)
        return chosen is not None and chosen in fresh
    except (OSError, ValueError, paths.PathOutsideRootError) as exc:
        log.debug("subgen hand-off: output check failed for %s: %s", canonical_path, exc)
        return False


def _mark_scans(
    conn: sqlite3.Connection,
    scan_ids: list[str | None],
    canonical_path: str,
    *,
    status: str,
    error: str | None = None,
) -> None:
    # Work on the raw JSON dicts so key order and the optional `worker_id` key
    # survive unchanged, and write back only when something was actually
    # changed.
    for scan_id in dict.fromkeys(sid for sid in scan_ids if sid is not None):
        row = conn.execute(
            "SELECT results_json FROM scans WHERE id = ?",
            (scan_id,),
        ).fetchone()
        if row is None:
            continue
        results: Any = json.loads(row[0])
        changed = False
        for entry in results:
            if (
                isinstance(entry, dict)
                and entry.get("path") == canonical_path
                and entry.get("status") == _PATH_STATUS_OK
            ):
                entry["status"] = status
                if error is not None:
                    entry["error"] = error
                changed = True
        if changed:
            conn.execute(
                "UPDATE scans SET results_json = ? WHERE id = ?",
                (json.dumps(results), scan_id),
            )


def _gather_scan_ids(conn: sqlite3.Connection, canonical_path: str) -> list[str | None]:
    open_rows = conn.execute(
        "SELECT scan_id, queued_at FROM subs_generated WHERE canonical_path = ? AND completed_at IS NULL",
        (canonical_path,),
    ).fetchall()
    scan_ids = [r[0] for r in open_rows]
    if open_rows:
        # #287 dedup: a re-search of an in-flight path REUSES the open
        # ledger row, which keeps the FIRST scan's id. A later scan of
        # the same path holds its own "ok" entry, so look at every scan
        # created since the row was queued as well. LIKE only narrows
        # the candidates; the exact path match happens on the dicts.
        needle = json.dumps(canonical_path)[1:-1]
        scan_ids += [
            r[0]
            for r in conn.execute(
                "SELECT id FROM scans WHERE created_at >= ? AND instr(results_json, ?) > 0 "
                "ORDER BY created_at",
                (min(r[1] for r in open_rows), needle),
            ).fetchall()
        ]
    return scan_ids


def apply_handoff(
    db_path: Path,
    job_id: str,
    from_worker: str,
    *,
    count: bool = True,
    hold: bool = False,
) -> bool:
    """Move a submitted job back to pending (or hold it) in one transaction.

    Returns False (and changes nothing) when the row is missing, not submitted,
    or owned by a different worker.
    """
    conn = sqlite3.connect(str(db_path), timeout=5, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status, worker_id, handoff_count, canonical_path FROM pending_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            status, stored_worker, handoff_count, canonical_path = row
            if (
                status != pending_queue.STATUS_SUBMITTED
                or subgen_workers.owner_worker_id(stored_worker) != from_worker
            ):
                conn.execute("ROLLBACK")
                return False

            new_count = int(handoff_count or 0) + (1 if count and not hold else 0)
            if hold:
                # D2: a non-NULL worker_id on a pending row means held for
                # that worker, "primary" stored literally.
                conn.execute(
                    "UPDATE pending_queue SET status = ?, worker_id = ?, "
                    "handoff_count = ?, submitted_generation = NULL WHERE id = ?",
                    (pending_queue.STATUS_PENDING, from_worker, new_count, job_id),
                )
            else:
                conn.execute(
                    "UPDATE pending_queue SET status = ?, worker_id = NULL, "
                    "handoff_count = ?, handed_off_from = ?, "
                    "submitted_generation = NULL WHERE id = ?",
                    (pending_queue.STATUS_PENDING, new_count, from_worker, job_id),
                )

            scan_ids = _gather_scan_ids(conn, canonical_path)
            conn.execute(
                "UPDATE subs_generated SET completed_at = ?, outcome = ? "
                "WHERE canonical_path = ? AND completed_at IS NULL",
                (time.time(), _OUTCOME_HANDED_OFF, canonical_path),
            )
            _mark_scans(
                conn,
                scan_ids,
                canonical_path,
                status=_PATH_STATUS_HANDED_OFF,
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


def apply_lost(db_path: Path, job_id: str, from_worker: str) -> bool:
    """Drop a submitted job lost a second time in one transaction.

    Returns False (and changes nothing) when the row is missing, not
    submitted, or owned by a different worker.
    """
    conn = sqlite3.connect(str(db_path), timeout=5, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT status, worker_id, canonical_path FROM pending_queue WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            status, stored_worker, canonical_path = row
            if (
                status != pending_queue.STATUS_SUBMITTED
                or subgen_workers.owner_worker_id(stored_worker) != from_worker
            ):
                conn.execute("ROLLBACK")
                return False

            scan_ids = _gather_scan_ids(conn, canonical_path)
            conn.execute("DELETE FROM pending_queue WHERE id = ?", (job_id,))
            conn.execute(
                "UPDATE subs_generated SET completed_at = ?, outcome = ? "
                "WHERE canonical_path = ? AND completed_at IS NULL",
                (time.time(), provenance.OUTCOME_NO_OUTPUT, canonical_path),
            )
            _mark_scans(
                conn,
                scan_ids,
                canonical_path,
                status=scan_store.PATH_STATUS_ORPHANED,
                error=scan_store.ORPHANED_RESTART_ERROR,
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()


class HandoffCoordinator:
    def __init__(self, *, db_path, pending, pool, registry, generations):
        self.db_path = db_path
        self.pending = pending
        self.pool = pool
        self.registry = registry
        self.generations = generations

    async def resolve_loss(self, job: PendingJob) -> str:
        """Decide one submitted job: FINISHED when its subtitle is on disk,
        otherwise HAND_OFF, HOLD or LOST from the worker's state and policy.

        FINISHED and a folder-job LOST change nothing in the database.
        HAND_OFF and HOLD are applied in one transaction; LOST is applied by
        apply_lost unless the row was already moved by another path. Errors
        from applying a decision propagate to the caller.
        """
        owner = subgen_workers.owner_worker_id(job.worker_id)
        if is_folder_job(job.canonical_path):
            return LOST
        if await asyncio.to_thread(has_output_on_disk, job.canonical_path, job.submitted_at):
            return FINISHED
        try:
            worker = self.registry.get(owner)
        except KeyError:
            state, policy = "disabled", "hand_off"
        else:
            state, policy = worker.state, worker.offline_policy
        decision = decide_loss(
            state=state,
            offline_policy=policy,
            handoff_count=job.handoff_count,
        )
        if decision == LOST:
            applied = await asyncio.to_thread(apply_lost, self.db_path, job.id, owner)
            if applied:
                log.warning(
                    "subgen job %s (%s) lost on worker %s a second time: dropped, scan result "
                    "orphaned, recorded as no output (auto-queue holds it back for %d days)",
                    job.id,
                    job.canonical_path,
                    owner,
                    provenance.NO_OUTPUT_COOLDOWN_S // 86400,
                )
            return LOST
        if decision == HAND_OFF:
            moved = await asyncio.to_thread(apply_handoff, self.db_path, job.id, owner, count=True)
        else:
            moved = await asyncio.to_thread(apply_handoff, self.db_path, job.id, owner, hold=True)
        if not moved:
            return LOST
        return decision

    async def worker_gone(self, worker_id: str) -> int:
        moved = 0
        for job in self.pending.submitted_for_worker(worker_id):
            if is_folder_job(job.canonical_path):
                continue
            try:
                decision = await self.resolve_loss(job)
            except Exception as exc:  # noqa: BLE001 — one job must not stop the sweep
                log.warning("subgen hand-off failed for job %s on worker %s: %s", job.id, worker_id, exc)
                continue
            if decision == FINISHED:
                # The feeder never sweeps an unreachable worker, so this is the
                # only automatic path that clears the row; the completion
                # watcher still closes the ledger row as written.
                if self.pending.remove_submitted(job.id, owner=worker_id):
                    log.info(
                        "subgen job %s on gone worker %s already finished (subtitle on disk), row dropped",
                        job.id,
                        worker_id,
                    )
            elif decision in (HAND_OFF, HOLD):
                moved += 1
        return moved
