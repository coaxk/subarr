"""Subgen worker list + editing API (#674, #679).

Lists workers with their live health/caps, validates and probes a candidate URL
before saving, swaps/reorders the persisted worker list, and exposes per-worker
state control and stop-now.  All probes go through the module-level
``probe_url`` seam so tests never touch the network.
"""

from __future__ import annotations

import time
import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import config, subgen_pool, subgen_workers
from ..subgen_client import SubgenCapabilities, SubgenClient
from . import onboarding

router = APIRouter(prefix="/api/subgen", tags=["subgen-workers"])

_PRIMARY_NEEDS_QUEUE = "worker 1 must run subarr-subgen with /queue before an extra worker can be enabled"
_TEST_NEEDS_QUEUE = "extra workers need subarr-subgen with /queue; this worker has no /queue"
_TEST_NEEDS_BATCH = "extra workers need subarr-subgen with /batch; this worker has no /batch"


class TestWorkerRequest(BaseModel):
    url: Any
    worker_id: str | None = None


class PutWorkersRequest(BaseModel):
    workers: list[dict[str, Any]]


class WorkerStateRequest(BaseModel):
    state: Any


async def probe_url(url: str) -> SubgenCapabilities:
    """Probe one candidate URL. Every probe in this module goes through here."""
    client = SubgenClient(base_url=url)
    try:
        return await client.probe_capabilities(timeout=subgen_pool.PROBE_TIMEOUT)
    finally:
        await client.aclose()


def normalise_url(url: str) -> str:
    """Canonical form for duplicate detection: lower-case scheme+host, drop the
    scheme-default port, keep the path case-sensitively with trailing "/"
    stripped, and discard query/fragment."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = {"http": 80, "https": 443}.get(scheme)
    netloc = host
    if port is not None and port != default_port:
        netloc = f"{host}:{port}"
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def wall_now() -> float:
    return time.time()


def primary_lacks_queue(health) -> bool:
    runtime = health.get(subgen_workers.PRIMARY_ID)
    caps = runtime.caps if runtime is not None else None
    return not (caps is not None and caps.has_queue is True)


def worker_entry(app_state, worker) -> dict:
    runtime = app_state.worker_health.get(worker.id)
    caps = runtime.caps
    if worker.is_primary:
        url = config.settings.subgen_url
        url_managed_by_env = config.env_is_set("subgen_url")
    else:
        url = worker.url
        url_managed_by_env = False
    reachable = None if runtime.probed is False else runtime.last_probe_ok is True
    draining = None
    if worker.state == "draining":
        draining = app_state.worker_control.drain_status(worker.id)
    return {
        "id": worker.id,
        "name": worker.name,
        "url": url,
        "state": worker.state,
        "level": worker.level,
        "offline_policy": worker.offline_policy,
        "path_overrides": dict(worker.path_overrides),
        "is_primary": worker.is_primary,
        "url_managed_by_env": url_managed_by_env,
        "reachable": reachable,
        "offline_since": runtime.unreachable_since_wall or None,
        "version": (caps.version or None) if caps is not None else None,
        "patch_rev": (caps.subarr_subgen_patch_rev or None) if caps is not None else None,
        "queue_cancel": bool(caps.queue_cancel) if caps is not None else False,
        "draining": draining,
        "held_count": len(app_state.pending_queue.held_for(worker.id)),
        "remove_when_drained": worker.remove_when_drained,
    }


def version_mismatch(app_state) -> list[dict] | None:
    health = app_state.worker_health
    pairs: set[tuple[Any, Any]] = set()
    entries: list[dict] = []
    for worker in app_state.subgen_workers.workers:
        if worker.state == "disabled":
            continue
        runtime = health.get(worker.id)
        caps = runtime.caps
        if caps is None:
            continue
        pairs.add((caps.version, caps.subarr_subgen_patch_rev))
        entries.append(
            {
                "id": worker.id,
                "name": worker.name,
                "version": caps.version,
                "patch_rev": caps.subarr_subgen_patch_rev,
            }
        )
    if len(pairs) > 1:
        return entries
    return None


def worker_warnings(app_state) -> list[dict]:
    try:
        workers = app_state.subgen_workers.workers
        if len(workers) < 2:
            return []
        health = app_state.worker_health
        pending = app_state.pending_queue
        now = wall_now()
        out: list[dict] = []
        for worker in workers:
            runtime = health.get(worker.id)
            since = runtime.unreachable_since_wall
            if since is None:
                continue
            if now - since < 86400:
                continue
            if len(pending.held_for(worker.id)) <= 0:
                continue
            out.append(
                {
                    "worker_id": worker.id,
                    "kind": "gone_with_held_jobs",
                    "hours": int((now - since) // 3600),
                }
            )
        return out
    except Exception:  # noqa: BLE001 — health warning must never break health_tasks
        return []


def _workers_response(app_state) -> dict[str, Any]:
    return {
        "workers": [worker_entry(app_state, w) for w in app_state.subgen_workers.workers],
        "version_mismatch": version_mismatch(app_state),
        "warnings": worker_warnings(app_state),
    }


@router.get("/workers")
async def list_workers(request: Request) -> dict[str, Any]:
    return _workers_response(request.app.state)


@router.post("/workers/test")
async def test_worker(body: TestWorkerRequest, request: Request) -> dict[str, Any]:
    try:
        url = subgen_workers._validate_url(body.url, body.worker_id or "test")
    except subgen_workers.WorkerConfigError as exc:
        raise HTTPException(422, detail=str(exc))

    app_state = request.app.state
    wanted = normalise_url(url)
    for worker in app_state.subgen_workers.workers:
        if body.worker_id is not None and worker.id == body.worker_id:
            continue
        worker_url = config.settings.subgen_url if worker.is_primary else worker.url
        if normalise_url(worker_url) == wanted:
            text = f"this URL is already used by worker {worker.name!r}"
            return {
                "ok": False,
                "version": None,
                "error": text,
                "detail": None,
                "has_queue": None,
                "has_batch": None,
                "refused": text,
            }

    caps = await probe_url(url)
    if not caps.reachable:
        cause = caps.probe_failure or "transport"
        return {
            "ok": False,
            "version": None,
            "error": f"subgen not reachable at this URL ({cause})",
            "detail": onboarding.probe_failure_hint(cause),
            "has_queue": False,
            "has_batch": False,
            "refused": None,
        }

    detail = "subarr-subgen" if caps.is_subarr_subgen else "vanilla (compat mode)"
    refused = None
    if body.worker_id != subgen_workers.PRIMARY_ID:
        if not caps.has_queue:
            refused = _TEST_NEEDS_QUEUE
        elif not caps.has_batch:
            refused = _TEST_NEEDS_BATCH
        elif primary_lacks_queue(app_state.worker_health):
            refused = _PRIMARY_NEEDS_QUEUE
    ok = refused is None
    return {
        "ok": ok,
        "version": caps.version,
        "error": refused,
        "detail": detail,
        "has_queue": caps.has_queue,
        "has_batch": caps.has_batch,
        "refused": refused,
    }


def _raw_entry_for_validation(entry: dict, current_by_id, fresh_ids: set[str]) -> dict:
    if "id" in entry:
        wid = entry["id"]
        current = current_by_id[wid]
        raw: dict[str, Any] = {
            "id": wid,
            "name": entry.get("name", current.name),
            "state": current.state,  # body state is ignored
            "level": entry.get("level", current.level),
            "offline_policy": entry.get("offline_policy", current.offline_policy),
            "path_overrides": entry.get("path_overrides", current.path_overrides),
            # body remove_when_drained is ignored
            "remove_when_drained": current.remove_when_drained,
        }
        if not current.is_primary:
            raw["url"] = entry.get("url", current.url)
        return raw

    wid = uuid.uuid4().hex[:8]
    while wid in fresh_ids:
        wid = uuid.uuid4().hex[:8]
    fresh_ids.add(wid)
    raw = {
        "id": wid,
        "state": "active",
        "remove_when_drained": False,
    }
    for key in ("name", "url", "level", "offline_policy", "path_overrides"):
        if key in entry:
            raw[key] = entry[key]
    return raw


@router.put("/workers")
async def put_workers(body: PutWorkersRequest, request: Request) -> dict[str, Any]:
    app_state = request.app.state
    registry = app_state.subgen_workers
    current_workers = list(registry.workers)
    current_by_id = {w.id: w for w in current_workers}
    entries = body.workers

    seen_ids: set[str] = set()
    for entry in entries:
        if "id" not in entry:
            continue
        rid = entry["id"]
        if not isinstance(rid, str) or rid not in current_by_id:
            raise HTTPException(422, detail=f"unknown worker id {rid!r}")
        if rid in seen_ids:
            raise HTTPException(422, detail=f"duplicate worker id {rid!r}")
        seen_ids.add(rid)
    if subgen_workers.PRIMARY_ID not in seen_ids:
        raise HTTPException(422, detail="the primary worker cannot be removed")

    fresh_ids = set(current_by_id)
    raw_entries = [_raw_entry_for_validation(entry, current_by_id, fresh_ids) for entry in entries]
    try:
        new_list = subgen_workers.parse_workers(raw_entries, primary_url=config.settings.subgen_url)
    except subgen_workers.WorkerConfigError as exc:
        raise HTTPException(422, detail=str(exc))

    new_by_id = {w.id: w for w in new_list}
    removed = [w for w in current_workers if w.id not in new_by_id]

    probe_ids: list[str] = []
    for entry, worker in zip(entries, new_list):
        if worker.is_primary:
            continue
        is_new = "id" not in entry
        if not is_new and worker.url == current_by_id[worker.id].url:
            continue

        target_norm = normalise_url(worker.url)
        duplicate_name = None
        for other in new_list:
            if other.id == worker.id:
                continue
            if normalise_url(other.url) == target_norm:
                duplicate_name = other.name
                break
        if duplicate_name is None and normalise_url(config.settings.subgen_url) == target_norm:
            primary = new_by_id.get(subgen_workers.PRIMARY_ID)
            duplicate_name = primary.name if primary is not None else "subgen"
        if duplicate_name is None:
            for gone in removed:
                if normalise_url(gone.url) == target_norm:
                    duplicate_name = gone.name
                    break
        if duplicate_name is not None:
            raise HTTPException(422, detail=f"this URL is already used by worker {duplicate_name!r}")

        if not is_new:
            pending = app_state.pending_queue
            if pending.submitted_for_worker(worker.id) or pending.held_for(worker.id):
                raise HTTPException(422, detail="drain this worker before changing its URL")

        caps = await probe_url(worker.url)
        if not caps.reachable:
            cause = caps.probe_failure or "transport"
            raise HTTPException(
                422,
                detail=(
                    f"cannot add or change worker {worker.name!r}: subgen not reachable at this URL ({cause})"
                ),
            )
        if not caps.has_queue:
            raise HTTPException(
                422,
                detail=f"cannot add or change worker {worker.name!r}: {_TEST_NEEDS_QUEUE}",
            )
        if not caps.has_batch:
            raise HTTPException(
                422,
                detail=f"cannot add or change worker {worker.name!r}: {_TEST_NEEDS_BATCH}",
            )
        if is_new and primary_lacks_queue(app_state.worker_health):
            raise HTTPException(422, detail=_PRIMARY_NEEDS_QUEUE)
        probe_ids.append(worker.id)

    try:
        await app_state.worker_control.replace_list(new_list, probe_ids=probe_ids)
    except subgen_workers.WorkerConfigError as exc:
        raise HTTPException(422, detail=str(exc))
    return _workers_response(app_state)


@router.post("/workers/{worker_id}/state")
async def set_worker_state(worker_id: str, body: WorkerStateRequest, request: Request) -> dict:
    app_state = request.app.state
    try:
        worker = app_state.subgen_workers.get(worker_id)
    except KeyError:
        raise HTTPException(404, detail="unknown worker")
    if (
        not worker.is_primary
        and worker.state == "disabled"
        and body.state in ("active", "paused")
        and primary_lacks_queue(app_state.worker_health)
    ):
        raise HTTPException(422, detail=_PRIMARY_NEEDS_QUEUE)
    try:
        updated = await app_state.worker_control.set_state(worker_id, body.state)
    except subgen_workers.WorkerConfigError as exc:
        raise HTTPException(422, detail=str(exc))
    return worker_entry(app_state, updated)


@router.post("/workers/{worker_id}/stop-now")
async def stop_worker_now(worker_id: str, request: Request) -> dict:
    app_state = request.app.state
    try:
        app_state.subgen_workers.get(worker_id)
    except KeyError:
        raise HTTPException(404, detail="unknown worker")
    try:
        moved = await app_state.worker_control.stop_now(worker_id)
    except subgen_workers.WorkerConfigError as exc:
        raise HTTPException(422, detail=str(exc))
    return {"moved": moved}
