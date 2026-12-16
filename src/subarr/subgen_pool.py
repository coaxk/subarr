"""Multi-subgen worker pool: worker routing and path translation (#674, #679)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from . import paths, subgen_client
from .libraries import Library
from .subgen_caps import caps_to_json, combine_caps
from .subgen_generations import GenerationStore
from .subgen_health import WorkerHealthBook
from .subgen_workers import PRIMARY_ID, Worker

log = logging.getLogger(__name__)

PROBE_TIMEOUT = httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=3.0)


def make_client_factory(
    client_cls: Callable[..., subgen_client.SubgenClient],
) -> Callable[[Worker], subgen_client.SubgenClient]:
    """Build a per-worker client factory: the primary takes no arguments (the
    legacy construction path), other workers pass base_url=w.url."""

    def build(worker: Worker) -> subgen_client.SubgenClient:
        if worker.is_primary:
            return client_cls()
        return client_cls(base_url=worker.url)

    return build


@dataclass
class WorkerQueue:
    worker_id: str
    queue: dict | None
    error: str | None


def _canonical_from_match(lib: Library, rel: str) -> str:
    """Build the canonical for a (library, relative) pair. A slugged library
    gets an '@<slug>/' head ('@<slug>/' when rel is empty); library 0 is just
    the relative part."""
    if lib.slug:
        return f"@{lib.slug}/{rel}" if rel else f"@{lib.slug}/"
    return rel


class SubgenPool:
    """Routes subgen calls across several workers (#674, #679)."""

    def __init__(
        self,
        workers: Sequence[Worker],
        *,
        health: WorkerHealthBook,
        generations: GenerationStore | None = None,
        client_factory: Callable[[Worker], subgen_client.SubgenClient] | None = None,
    ):
        self._workers: tuple[Worker, ...] = tuple(workers)
        self._health = health
        self._generations = generations
        if client_factory is None:
            client_factory = lambda w: subgen_client.SubgenClient(base_url=w.url)
        self._clients: dict[str, subgen_client.SubgenClient] = {
            w.id: client_factory(w) for w in self._workers
        }
        self._saved_caps_json: dict[str, str] = {}

    @property
    def workers(self) -> tuple[Worker, ...]:
        return self._workers

    @property
    def health(self) -> WorkerHealthBook:
        return self._health

    @property
    def generations(self) -> GenerationStore | None:
        return self._generations

    def enabled(self) -> list[Worker]:
        return [w for w in self._workers if w.state != "disabled"]

    def multi(self) -> bool:
        return len(self.enabled()) > 1

    def legacy_single(self) -> bool:
        enabled = self.enabled()
        return not enabled or (len(enabled) == 1 and enabled[0].is_primary)

    def worker(self, worker_id: str) -> Worker:
        for w in self._workers:
            if w.id == worker_id:
                return w
        raise KeyError(worker_id)

    def client(self, worker_id: str) -> subgen_client.SubgenClient:
        if worker_id not in self._clients:
            raise KeyError(worker_id)
        return self._clients[worker_id]

    def caps(self, worker_id: str) -> subgen_client.SubgenCapabilities | None:
        return self._health.get(worker_id).caps

    def _target(self, worker_id: str | None) -> str:
        target = PRIMARY_ID if worker_id is None else worker_id
        self.worker(target)
        return target

    def _bump(self, worker_id: str) -> None:
        if self._generations is None:
            return
        try:
            self._generations.bump(worker_id)
        except Exception as exc:  # noqa: BLE001 — generation writes are best-effort
            log.warning("subgen generation store write failed for %s: %s", worker_id, exc)

    def _save_caps(self, worker_id: str, caps: subgen_client.SubgenCapabilities) -> None:
        if self._generations is None:
            return
        raw = caps_to_json(caps)
        if self._saved_caps_json.get(worker_id) == raw:
            return
        try:
            self._generations.save_caps(worker_id, raw)
        except Exception as exc:  # noqa: BLE001 — generation writes are best-effort
            log.warning("subgen generation store write failed for %s: %s", worker_id, exc)
            return
        self._saved_caps_json[worker_id] = raw

    async def queue(self, worker_id: str | None = None) -> dict:
        target = self._target(worker_id)
        try:
            if self.multi():
                return await self.client(target).queue(timeout=PROBE_TIMEOUT)
            return await self.client(target).queue()
        except Exception:
            self._bump(target)
            raise

    async def queue_cancel(self, path: str, *, worker_id: str | None = None) -> dict:
        return await self.client(self._target(worker_id)).queue_cancel(path)

    async def batch(self, directory: str, *, worker_id: str | None = None, **kw) -> tuple[int, dict]:
        return await self.client(self._target(worker_id)).batch(directory, **kw)

    async def queue_all(self, *, skip_unreachable: bool = False) -> list[WorkerQueue]:
        enabled = self.enabled()
        multi = self.multi()

        async def read(worker: Worker) -> WorkerQueue:
            if skip_unreachable and self._health.get(worker.id).consecutive_unreachable >= 2:
                return WorkerQueue(worker.id, None, "marked unreachable")
            try:
                client = self.client(worker.id)
                if multi:
                    body = await client.queue(timeout=PROBE_TIMEOUT)
                else:
                    body = await client.queue()
            except Exception as exc:  # noqa: BLE001 — per-worker error entry, never raise
                self._bump(worker.id)
                return WorkerQueue(worker.id, None, str(exc) or type(exc).__name__)
            return WorkerQueue(worker.id, body, None)

        return list(await asyncio.gather(*(read(worker) for worker in enabled)))

    async def probe_worker(self, worker_id: str) -> subgen_client.SubgenCapabilities:
        target = self._target(worker_id)
        client = self.client(target)
        if self.multi():
            caps = await client.probe_capabilities(timeout=PROBE_TIMEOUT)
        else:
            caps = await client.probe_capabilities()
        self._health.record_probe(target, caps)
        if caps.reachable:
            self._save_caps(target, caps)
        else:
            self._bump(target)
        return caps

    async def probe_capabilities(self) -> subgen_client.SubgenCapabilities:
        enabled = self.enabled()
        if not enabled:
            return subgen_client.SubgenCapabilities.unreachable()
        results = await asyncio.gather(*(self.probe_worker(worker.id) for worker in enabled))
        if len(results) == 1:
            return results[0]
        return combine_caps(list(zip(enabled, results)))

    def combined_caps(self) -> subgen_client.SubgenCapabilities:
        return combine_caps([(worker, self._health.get(worker.id).caps) for worker in self.enabled()])

    def eligible_workers(self, canonical: str | None = None) -> list[Worker]:
        eligible: list[tuple[int, int, Worker]] = []
        for index, w in enumerate(self._workers):
            if w.state != "active":
                continue
            if not self._health.is_eligible(w.id):
                continue
            if canonical is not None and not paths.worker_mounts(w, canonical):
                continue
            eligible.append((w.level, index, w))
        eligible.sort(key=lambda item: (item[0], item[1]))
        return [w for _, _, w in eligible]

    def select_worker(self, *, canonical: str | None = None, subgen_path: str | None = None) -> Worker:
        enabled = self.enabled()
        if not enabled:
            raise subgen_client.SubgenUnavailable("no enabled subgen worker")
        if not self.multi():
            return enabled[0]
        if subgen_path is not None and canonical is None:
            matched = paths.match_subgen_path(subgen_path, None)
            canonical = _canonical_from_match(*matched) if matched is not None else None
        candidates = self.eligible_workers(canonical)
        if not candidates:
            raise subgen_client.SubgenUnavailable("no eligible subgen worker")
        return candidates[0]

    def _translate(self, subgen_path: str, worker: Worker) -> str:
        if worker.is_primary:
            return subgen_path
        matched = paths.match_subgen_path(subgen_path, None)
        if matched is None:
            return subgen_path
        canonical = _canonical_from_match(*matched)
        translated = paths.canonical_to_subgen_batch(canonical, worker)
        if subgen_path.endswith("/") and not translated.endswith("/"):
            translated += "/"
        return translated

    async def status(self) -> dict:
        worker = self.select_worker()
        if self.multi():
            return await self.client(worker.id).status(timeout=PROBE_TIMEOUT)
        return await self.client(worker.id).status()

    async def detect_language_robust(
        self, path: str, chunks: int = 3, chunk_length_s: int = 30, track: int | None = None
    ) -> dict:
        worker = self.select_worker(subgen_path=path)
        translated = self._translate(path, worker)
        return await self.client(worker.id).detect_language_robust(
            translated, chunks=chunks, chunk_length_s=chunk_length_s, track=track
        )

    async def asr(
        self,
        path: str | None = None,
        *,
        local_file: str | None = None,
        task: str = "transcribe",
        language: str | None = None,
        kwargs: dict | None = None,
        initial_prompt: str | None = None,
        base: str | None = None,
        return_language: bool = False,
        timeout_s: float = 7200.0,
    ):
        if path:
            worker = self.select_worker(subgen_path=path)
            translated: str | None = self._translate(path, worker)
        else:
            worker = self.select_worker()
            translated = None
        return await self.client(worker.id).asr(
            translated,
            local_file=local_file,
            task=task,
            language=language,
            kwargs=kwargs,
            initial_prompt=initial_prompt,
            base=base,
            return_language=return_language,
            timeout_s=timeout_s,
        )

    async def post_config(self, **kw):
        return await self.client(PRIMARY_ID).post_config(**kw)

    async def aclose(self) -> None:
        for worker_id, client in self._clients.items():
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001 — one failing client must not stop the rest
                log.warning("closing subgen client for worker %r failed", worker_id)


def is_multi_pool(obj) -> bool:
    """Whether the worker-aware code paths must be used (#674, #679).

    Answers "must the worker-aware code paths be used": more than one enabled
    worker, or one enabled worker that is not the primary.

    Requires callable `multi` and `queue_all` attributes. True when `multi()`
    returns True; otherwise, if `obj` has a callable `legacy_single`, true when
    `legacy_single()` returns False. Only real booleans count, so a mock whose
    methods return truthy mocks is not a multi pool. Any other object — a plain SubgenClient, a
    test fake with only queue(), None — is False. Never raises (an exception
    is False).
    """
    multi = getattr(obj, "multi", None)
    queue_all = getattr(obj, "queue_all", None)
    if not callable(multi) or not callable(queue_all):
        return False
    try:
        if multi() is True:
            return True
        legacy_single = getattr(obj, "legacy_single", None)
        if callable(legacy_single):
            return legacy_single() is False
        return False
    except Exception:  # noqa: BLE001 — a broken fake is simply not a multi pool
        return False
