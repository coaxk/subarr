"""Multi-subgen worker pool: worker routing and path translation (#674, #679)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from . import paths, subgen_client
from .libraries import Library
from .subgen_client import SubgenCapabilities
from .subgen_generations import GenerationStore
from .subgen_health import WorkerHealthBook
from .subgen_workers import PRIMARY_ID, Worker

log = logging.getLogger(__name__)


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

    def worker(self, worker_id: str) -> Worker:
        for w in self._workers:
            if w.id == worker_id:
                return w
        raise KeyError(worker_id)

    def client(self, worker_id: str) -> subgen_client.SubgenClient:
        if worker_id not in self._clients:
            raise KeyError(worker_id)
        return self._clients[worker_id]

    def caps(self, worker_id: str) -> SubgenCapabilities | None:
        return self._health.get(worker_id).caps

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
