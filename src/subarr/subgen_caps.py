"""Combined capabilities across subgen workers and caps persistence (#674, #679)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence

from .subgen_client import SubgenCapabilities
from .subgen_workers import Worker

FEATURE_FLAGS: tuple[str, ...] = (
    "audio_language_override",
    "queue_cancel",
    "robust_language_detection",
    "detect_language_track",
    "async_config",
    "per_request_kwargs",
    "per_request_task",
    "asr_arena",
    "asr_vanilla_base",
    "asr_detected_language",
    "ignore_forced_subtitles",
    "ignore_image_subtitles",
    "bypass_skip",
    "runtime_config",
    "request_ignore_forced",
)

LIVENESS_FIELDS: tuple[str, ...] = ("reachable", "has_queue", "has_batch")


def combine_caps(per_worker: Sequence[tuple[Worker, SubgenCapabilities | None]]) -> SubgenCapabilities:
    """Combine probed worker capabilities into one logical subgen view.

    Input is the enabled workers in list order; a None caps entry means the
    worker was never probed. A single worker's caps object is returned as-is so
    a one-worker install keeps exact object identity (#674).
    """
    if len(per_worker) == 1:
        only = per_worker[0][1]
        return only if only is not None else SubgenCapabilities.unreachable()

    probed = [(worker, caps) for worker, caps in per_worker if caps is not None]
    if not probed:
        return SubgenCapabilities.unreachable()

    base = next((caps for worker, caps in probed if worker.is_primary and caps.reachable), None)
    if base is None:
        base = next((caps for _, caps in probed if caps.reachable), None)
    if base is None:
        base = next((caps for worker, caps in probed if worker.is_primary), probed[0][1])

    updates: dict[str, object] = {
        field: any(getattr(caps, field) for _, caps in probed) for field in LIVENESS_FIELDS
    }
    live = [caps for _, caps in probed if caps.reachable]
    for field in (*FEATURE_FLAGS, "is_subarr_subgen"):
        updates[field] = all(getattr(caps, field) for caps in live) if live else getattr(base, field)
    return dataclasses.replace(base, **updates)


def caps_to_json(caps: SubgenCapabilities) -> str:
    return json.dumps(dataclasses.asdict(caps))


def caps_from_json(raw: str) -> SubgenCapabilities | None:
    """Parse persisted caps JSON; malformed input returns None, never raises."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        fields = {field.name: field for field in dataclasses.fields(SubgenCapabilities)}
        kwargs: dict[str, object] = {}
        for name, value in data.items():
            field = fields.get(name)
            if field is None:
                continue
            annotation = field.type if isinstance(field.type, str) else str(field.type)
            if "tuple" in annotation and value is not None:
                if not isinstance(value, (list, tuple)):
                    return None
                value = tuple(value)
            kwargs[name] = value
        return SubgenCapabilities(**kwargs)
    except Exception:  # noqa: BLE001 — persisted caps must never raise on garbage
        return None
