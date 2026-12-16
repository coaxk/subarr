"""User control of a subgen worker's state (#674, #679).

Pause, resume, disable (draining a busy worker), stop now, and remove.  Every
state change goes through the registry so the persisted worker list stays the
single source of truth, and then awaits ``on_pool_change`` so the app rebuilds
its SubgenPool against the new worker tuple.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging

from . import paths, subgen_handoff, subgen_workers

log = logging.getLogger(__name__)

_SETTABLE_STATES = ("active", "paused", "disabled")


class WorkerControl:
    def __init__(
        self,
        *,
        registry,
        pool_provider,
        pending,
        coordinator,
        on_pool_change,
        probe_now=None,
    ):
        self._registry = registry
        self._pool_provider = pool_provider
        self._pending = pending
        self._coordinator = coordinator
        self.on_pool_change = on_pool_change
        self._probe_now = probe_now
        self._lock = asyncio.Lock()

    # ── registry helpers ────────────────────────────────────────────

    async def _save(self, new_worker) -> None:
        """Replace one worker in place (same position) and rebuild the pool."""
        new_tuple = tuple(new_worker if w.id == new_worker.id else w for w in self._registry.workers)
        self._registry.replace(new_tuple)
        await self.on_pool_change()

    async def _delete(self, worker_id: str) -> None:
        new_tuple = tuple(w for w in self._registry.workers if w.id != worker_id)
        self._registry.replace(new_tuple)
        await self.on_pool_change()

    def _other_enabled_count(self, worker_id: str) -> int:
        return sum(1 for w in self._registry.workers if w.id != worker_id and w.state in ("active", "paused"))

    def _guard_last_enabled(self, worker_id: str) -> None:
        if self._other_enabled_count(worker_id) == 0:
            raise subgen_workers.WorkerConfigError("cannot disable the last enabled worker")

    def _forget_generation(self, worker_id: str) -> None:
        generations = getattr(self._coordinator, "generations", None)
        if generations is None:
            return
        try:
            generations.forget(worker_id)
        except Exception as exc:  # noqa: BLE001 — best-effort generation cleanup
            log.warning("worker %s: generation forget failed: %s", worker_id, exc)

    async def _probe(self, worker_id: str) -> None:
        try:
            if self._probe_now is not None:
                await self._probe_now(worker_id)
            else:
                await self._pool_provider().probe_worker(worker_id)
        except Exception as exc:  # noqa: BLE001 — re-enable must not fail on a down worker
            log.warning("worker %s: probe after re-enable failed: %s", worker_id, exc)

    # ── state control ───────────────────────────────────────────────

    async def set_state(self, worker_id: str, state: str):
        async with self._lock:
            worker = self._registry.get(worker_id)
            if state not in _SETTABLE_STATES:
                raise subgen_workers.WorkerConfigError(
                    f"worker {worker_id!r}: state must be one of {_SETTABLE_STATES}"
                )

            if state == "active":
                if worker.state == "active" and not worker.remove_when_drained:
                    return worker
                previous = worker.state
                if previous == "disabled":
                    self._pool_provider().health.drop(worker_id)
                await self._save(dataclasses.replace(worker, state="active", remove_when_drained=False))
                if previous == "disabled":
                    await self._probe(worker_id)
                return self._registry.get(worker_id)

            if state == worker.state:
                return worker

            if state == "paused":
                await self._save(dataclasses.replace(worker, state="paused"))
                return self._registry.get(worker_id)

            # state == "disabled"
            self._guard_last_enabled(worker_id)
            if self._pending.submitted_for_worker(worker_id):
                if worker.state == "draining":
                    return worker
                await self._save(dataclasses.replace(worker, state="draining"))
                return self._registry.get(worker_id)

            await self._save(dataclasses.replace(worker, state="disabled"))
            for job in self._pending.held_for(worker_id):
                self._pending.release_hold(job.id)
            return self._registry.get(worker_id)

    def drain_status(self, worker_id: str) -> dict:
        self._registry.get(worker_id)
        return {"left": len(self._pending.submitted_for_worker(worker_id))}

    @staticmethod
    def _queue_paths(raw) -> set[str]:
        out: set[str] = set()
        if not isinstance(raw, (list, tuple)):
            return out
        for entry in raw:
            if isinstance(entry, dict):
                path = entry.get("path")
                if path:
                    out.add(path)
        return out

    async def _complete_drain_if_empty(self, worker) -> bool:
        if self._pending.submitted_for_worker(worker.id) or self._pending.held_for(worker.id):
            return False
        if worker.remove_when_drained:
            await self._delete(worker.id)
            self._forget_generation(worker.id)
            self._pool_provider().health.drop(worker.id)
            log.info("worker %s drain complete: removed", worker.id)
        else:
            await self._save(dataclasses.replace(worker, state="disabled"))
            log.info("worker %s drain complete: disabled", worker.id)
        return True

    async def drain_tick(self, queues=None) -> bool:
        async with self._lock:
            changed = False
            draining = [w for w in self._registry.workers if w.state == "draining"]
            for worker in draining:
                try:
                    pool = self._pool_provider()
                    unreachable = False
                    queue = None
                    if queues is None:
                        try:
                            queue = await pool.queue(worker_id=worker.id)
                        except Exception as exc:  # noqa: BLE001 — unreadable queue skips worker
                            log.warning(
                                "drain tick: queue read failed for worker %s: %s",
                                worker.id,
                                exc,
                            )
                            unreachable = True
                        else:
                            if not isinstance(queue, dict):
                                unreachable = True
                    elif isinstance(queues, dict):
                        if worker.id not in queues:
                            unreachable = True
                        else:
                            queue = queues[worker.id]
                            if not isinstance(queue, dict):
                                unreachable = True
                    else:
                        unreachable = True

                    if unreachable:
                        released = 0
                        for held in self._pending.held_for(worker.id):
                            if self._pending.release_hold(held.id):
                                released += 1
                        if released:
                            log.info(
                                "drain: worker %s unreachable, released %d held job(s)",
                                worker.id,
                                released,
                            )
                        if await self._complete_drain_if_empty(worker):
                            changed = True
                        continue

                    for held in self._pending.held_for(worker.id):
                        self._pending.release_hold(held.id)

                    queued = self._queue_paths(queue.get("queued"))
                    processing = self._queue_paths(queue.get("processing"))
                    for job in self._pending.submitted_for_worker(worker.id):
                        try:
                            if subgen_handoff.is_folder_job(job.canonical_path):
                                continue
                            try:
                                mapped = paths.canonical_to_subgen_batch(job.canonical_path, worker)
                            except ValueError:
                                continue
                            if mapped in processing or mapped not in queued:
                                continue
                            if getattr(pool.caps(worker.id), "queue_cancel", False) is not True:
                                continue
                            try:
                                resp = await pool.queue_cancel(mapped, worker_id=worker.id)
                            except Exception as exc:  # noqa: BLE001 — leave the job on the worker
                                log.warning(
                                    "drain tick: cancel failed for %s on worker %s: %s",
                                    job.canonical_path,
                                    worker.id,
                                    exc,
                                )
                                continue
                            if not isinstance(resp, dict) or resp.get("cancelled") is not True:
                                continue
                            await asyncio.to_thread(
                                subgen_handoff.apply_handoff,
                                self._coordinator.db_path,
                                job.id,
                                worker.id,
                                count=False,
                            )
                        except Exception as exc:  # noqa: BLE001 — one job must not stop the rest
                            log.warning(
                                "drain tick: job %s on worker %s failed: %s",
                                job.id,
                                worker.id,
                                exc,
                            )
                            continue

                    if await self._complete_drain_if_empty(worker):
                        changed = True
                except Exception as exc:  # noqa: BLE001 — one worker must not stop the tick
                    log.warning("drain tick: worker %s failed: %s", worker.id, exc)
                    continue
            return changed

    async def stop_now(self, worker_id: str) -> int:
        async with self._lock:
            worker = self._registry.get(worker_id)
            self._guard_last_enabled(worker_id)
            pool = self._pool_provider()
            moved = 0
            for job in self._pending.submitted_for_worker(worker_id):
                try:
                    try:
                        finished = await asyncio.to_thread(
                            subgen_handoff.has_output_on_disk,
                            job.canonical_path,
                            job.submitted_at,
                        )
                    except Exception as exc:  # noqa: BLE001 — output check is best-effort
                        log.debug(
                            "stop now: output check failed for job %s on worker %s: %s",
                            job.id,
                            worker_id,
                            exc,
                        )
                        finished = False
                    if finished is True:
                        self._pending.remove_submitted(job.id, owner=worker_id)
                        log.info(
                            "stop now: job %s on worker %s already finished (subtitle on disk), row dropped",
                            job.id,
                            worker_id,
                        )
                        continue
                    try:
                        if getattr(pool.caps(worker_id), "queue_cancel", False) is True:
                            try:
                                mapped = paths.canonical_to_subgen_batch(job.canonical_path, worker)
                            except ValueError:
                                mapped = None
                            if mapped is not None:
                                try:
                                    resp = await pool.queue_cancel(mapped, worker_id=worker_id)
                                except Exception as exc:  # noqa: BLE001 — cancel is best-effort
                                    log.info(
                                        "stop now: cancel failed for %s on worker %s: %s",
                                        job.canonical_path,
                                        worker_id,
                                        exc,
                                    )
                                else:
                                    if not (isinstance(resp, dict) and resp.get("cancelled") is True):
                                        log.info(
                                            "stop now: cancel not accepted for %s on worker %s: %r",
                                            job.canonical_path,
                                            worker_id,
                                            resp,
                                        )
                    except Exception as exc:  # noqa: BLE001 — cancel is best-effort
                        log.info(
                            "stop now: cancel setup failed for %s on worker %s: %s",
                            job.canonical_path,
                            worker_id,
                            exc,
                        )
                    ok = await asyncio.to_thread(
                        subgen_handoff.apply_handoff,
                        self._coordinator.db_path,
                        job.id,
                        worker_id,
                        count=False,
                    )
                    if ok:
                        moved += 1
                except Exception as exc:  # noqa: BLE001 — one job must not stop the rest
                    log.warning(
                        "stop now: hand-off failed for job %s on worker %s: %s",
                        job.id,
                        worker_id,
                        exc,
                    )
            for held in self._pending.held_for(worker_id):
                self._pending.release_hold(held.id)
            await self._save(dataclasses.replace(worker, state="disabled"))
            return moved

    async def remove(self, worker_id: str) -> str:
        async with self._lock:
            return await self._remove_locked(worker_id)

    async def _remove_locked(self, worker_id: str) -> str:
        if worker_id == subgen_workers.PRIMARY_ID:
            raise subgen_workers.WorkerConfigError("the primary worker cannot be removed")
        worker = self._registry.get(worker_id)
        if worker.state != "disabled":
            self._guard_last_enabled(worker_id)
        submitted = self._pending.submitted_for_worker(worker_id)
        held = self._pending.held_for(worker_id)
        if submitted or held:
            if worker.state == "draining":
                if not worker.remove_when_drained:
                    await self._save(dataclasses.replace(worker, remove_when_drained=True))
                return "draining"
            await self._save(dataclasses.replace(worker, state="draining", remove_when_drained=True))
            return "draining"
        await self._delete(worker_id)
        self._forget_generation(worker_id)
        self._pool_provider().health.drop(worker_id)
        return "removed"

    async def replace_list(self, workers, *, probe_ids=()) -> dict[str, str]:
        """Replace the worker list preserving order, then remove omitted workers.

        ``workers`` is the new list in the order the user wants it; any
        currently-registered worker absent from it is removed afterwards (which
        may leave it draining when it still has jobs).  Holds the lock for the
        whole operation so state changes cannot interleave with the swap.
        """
        async with self._lock:
            # The caller built `workers` before awaiting its pre-save probes, so a
            # drain tick, Stop now or state change may have landed since. State and
            # remove_when_drained are not edited through this path: take them from
            # the registry as it is now, and refuse a list naming a worker that has
            # gone meanwhile (a finished drain) rather than bring it back. Only
            # workers being probed (new or URL-changed) may be absent.
            current = {w.id: w for w in self._registry.workers}
            rebased = []
            for w in workers:
                now = current.get(w.id)
                if now is None:
                    if w.id not in probe_ids:
                        raise subgen_workers.WorkerConfigError(
                            f"worker {w.id!r} no longer exists; reload the worker list and try again"
                        )
                    rebased.append(w)
                else:
                    rebased.append(
                        dataclasses.replace(w, state=now.state, remove_when_drained=now.remove_when_drained)
                    )
            workers = rebased
            new_ids = {w.id for w in workers}
            removed = [w for w in self._registry.workers if w.id not in new_ids]
            if any(w.id == subgen_workers.PRIMARY_ID for w in removed):
                raise subgen_workers.WorkerConfigError("the primary worker cannot be removed")
            if any(w.state != "disabled" for w in removed) and not any(
                w.state in ("active", "paused") for w in workers
            ):
                raise subgen_workers.WorkerConfigError("cannot remove the last enabled worker")

            for worker_id in probe_ids:
                self._pool_provider().health.drop(worker_id)

            self._registry.replace(tuple(workers) + tuple(removed))
            await self.on_pool_change()

            result = {w.id: await self._remove_locked(w.id) for w in removed}

            still_present = {w.id for w in self._registry.workers}
            for worker_id in probe_ids:
                if worker_id in still_present:
                    await self._probe(worker_id)
            return result
