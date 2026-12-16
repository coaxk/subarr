"""Subgen worker configuration model and persisted worker list (#674, #679)."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit, urlunsplit

from . import config, config_store

log = logging.getLogger(__name__)

PRIMARY_ID = "primary"
STATES = ("active", "paused", "draining", "disabled")
POLICIES = ("hand_off", "keep")
NOT_MOUNTED = None


class WorkerConfigError(ValueError):
    """Invalid subgen worker configuration."""


@dataclass(frozen=True)
class Worker:
    id: str
    name: str
    url: str
    state: str = "active"
    level: int = 1
    offline_policy: str = "hand_off"
    path_overrides: Mapping[str, str | None] = field(default_factory=dict)
    remove_when_drained: bool = False

    @property
    def is_primary(self) -> bool:
        return self.id == PRIMARY_ID

    @property
    def enabled(self) -> bool:
        return self.state != "disabled"

    @property
    def takes_new_work(self) -> bool:
        return self.state == "active"


def storage_worker_id(worker_id: str | None) -> str | None:
    if worker_id is None or worker_id == PRIMARY_ID:
        return None
    return worker_id


def owner_worker_id(stored: str | None) -> str:
    if stored is None:
        return PRIMARY_ID
    return stored


def _validate_url(raw_url: object, wid: str) -> str:
    if not isinstance(raw_url, str):
        raise WorkerConfigError(f"worker {wid!r}: url must be a string")
    url = raw_url.strip().rstrip("/")
    if not url:
        raise WorkerConfigError(f"worker {wid!r}: url must be a non-empty http(s) URL")
    try:
        parsed = urlsplit(url)
    except ValueError as e:
        raise WorkerConfigError(f"worker {wid!r}: url is not a valid URL") from e
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise WorkerConfigError(f"worker {wid!r}: url must be a non-empty http(s) URL")
    return url


def _parse_name(entry: dict, wid: str, *, default: str) -> str:
    if "name" not in entry:
        return default
    raw = entry["name"]
    if not isinstance(raw, str) or not raw.strip():
        raise WorkerConfigError(f"worker {wid!r}: name must be a non-empty string")
    return raw.strip()


def _parse_overrides(entry: dict, wid: str) -> dict[str, str | None]:
    if "path_overrides" not in entry:
        return {}
    raw = entry["path_overrides"]
    if not isinstance(raw, dict):
        raise WorkerConfigError(f"worker {wid!r}: path_overrides must be a dict")
    out: dict[str, str | None] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise WorkerConfigError(f"worker {wid!r}: path_overrides key must be a string")
        if value is None:
            out[key] = None
        elif isinstance(value, str) and value.strip():
            out[key] = value
        else:
            raise WorkerConfigError(
                f"worker {wid!r}: path_overrides value must be None or a non-empty string"
            )
    return out


def parse_workers(raw: object, *, primary_url: str) -> tuple[Worker, ...]:
    if raw is None:
        entries: list[object] = []
    elif isinstance(raw, list):
        entries = raw
    else:
        raise WorkerConfigError("subgen_workers must be a list")

    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise WorkerConfigError(f"worker[{i}] must be a dict")

    resolved_ids: list[str | None] = []
    for i, entry in enumerate(entries):
        if "id" in entry:
            raw_id = entry["id"]
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise WorkerConfigError(f"worker[{i}]: id must be a non-empty string")
            resolved_ids.append(raw_id.strip())
        else:
            resolved_ids.append(None)

    primary_count = sum(1 for rid in resolved_ids if rid == PRIMARY_ID)
    if primary_count > 1:
        raise WorkerConfigError("duplicate worker id 'primary'")
    has_primary = primary_count == 1

    out: list[Worker] = []
    seen: set[str] = set()
    if not has_primary:
        out.append(Worker(id=PRIMARY_ID, name="subgen", url=primary_url))
        seen.add(PRIMARY_ID)

    for entry, rid in zip(entries, resolved_ids):
        assert isinstance(entry, dict)
        is_primary = rid == PRIMARY_ID
        if is_primary:
            wid = PRIMARY_ID
        elif rid is None:
            wid = uuid.uuid4().hex[:8]
            while wid in seen:
                wid = uuid.uuid4().hex[:8]
        else:
            wid = rid
        if wid in seen:
            raise WorkerConfigError(f"duplicate worker id {wid!r}")
        seen.add(wid)

        name = _parse_name(entry, wid, default="subgen" if is_primary else wid)

        state = entry.get("state", "active")
        if not isinstance(state, str) or state not in STATES:
            raise WorkerConfigError(f"worker {wid!r}: state must be one of {STATES}")

        offline_policy = entry.get("offline_policy", "hand_off")
        if not isinstance(offline_policy, str) or offline_policy not in POLICIES:
            raise WorkerConfigError(f"worker {wid!r}: offline_policy must be one of {POLICIES}")

        level = entry.get("level", 1)
        if isinstance(level, bool) or not isinstance(level, int) or level < 1:
            raise WorkerConfigError(f"worker {wid!r}: level must be an integer >= 1")

        remove_when_drained = entry.get("remove_when_drained", False)
        if not isinstance(remove_when_drained, bool):
            raise WorkerConfigError(f"worker {wid!r}: remove_when_drained must be a bool")

        path_overrides = _parse_overrides(entry, wid)

        if is_primary:
            url = primary_url
        else:
            if "url" not in entry:
                raise WorkerConfigError(f"worker {wid!r}: url is required")
            url = _validate_url(entry["url"], wid)

        out.append(
            Worker(
                id=wid,
                name=name,
                url=url,
                state=state,
                level=level,
                offline_policy=offline_policy,
                path_overrides=path_overrides,
                remove_when_drained=remove_when_drained,
            )
        )

    return tuple(out)


def worker_to_dict(w: Worker) -> dict:
    d: dict = {
        "id": w.id,
        "name": w.name,
        "state": w.state,
        "level": w.level,
        "offline_policy": w.offline_policy,
        "path_overrides": dict(w.path_overrides),
        "remove_when_drained": w.remove_when_drained,
    }
    if not w.is_primary:
        d["url"] = w.url
    return d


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


def primary_url_clash(url: str, workers: Sequence[Worker]) -> Worker | None:
    try:
        wanted = normalise_url(url)
    except ValueError:
        return None
    for worker in workers:
        if worker.is_primary:
            continue
        try:
            worker_url = normalise_url(worker.url)
        except ValueError:
            continue
        if worker_url == wanted:
            return worker
    return None


def _primary_only(primary_url: str) -> tuple[Worker, ...]:
    return (Worker(id=PRIMARY_ID, name="subgen", url=primary_url),)


def load_workers() -> tuple[tuple[Worker, ...], bool]:
    primary_url = config.settings.subgen_url
    data, read_ok = config_store.load_overrides_result()
    if not read_ok:
        return _primary_only(primary_url), False
    try:
        return parse_workers(data.get("subgen_workers"), primary_url=primary_url), True
    except WorkerConfigError as exc:
        log.error("invalid subgen_workers configuration: %s", exc)
        return _primary_only(primary_url), False


def save_workers(workers: Sequence[Worker]) -> None:
    config_store.save_override("subgen_workers", [worker_to_dict(w) for w in workers])


class WorkerRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: tuple[Worker, ...] | None = None
        self.reload()
        url = config.settings.subgen_url
        clash = primary_url_clash(url, self.workers)
        if clash is not None:
            log.error(
                "SUBGEN_URL %s is the same as subgen worker %s (%s); both will receive "
                "jobs as separate workers until one URL changes",
                url,
                clash.id,
                clash.name,
            )

    @property
    def workers(self) -> tuple[Worker, ...]:
        with self._lock:
            return self._workers or ()

    def get(self, worker_id: str) -> Worker:
        for w in self.workers:
            if w.id == worker_id:
                return w
        raise KeyError(worker_id)

    def reload(self) -> None:
        loaded, read_ok = load_workers()
        with self._lock:
            if read_ok or self._workers is None:
                self._workers = loaded
                return
            log.error("subgen_workers unreadable; keeping the loaded worker list")
            primary_url = config.settings.subgen_url
            self._workers = tuple(replace(w, url=primary_url) if w.is_primary else w for w in self._workers)

    def replace(self, workers: Sequence[Worker]) -> None:
        validated = parse_workers(
            [worker_to_dict(w) for w in workers],
            primary_url=config.settings.subgen_url,
        )
        save_workers(validated)
        with self._lock:
            self._workers = validated
