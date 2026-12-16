"""GET /api/queue — Featured Queue: unified view across live subgen state +
subarr's scan-store history. Plus /requeue, /delete, /clear-history actions.

Before v1.1.1 this endpoint just proxied subgen's /queue, which meant any
submission that subgen accepted (HTTP 200) but skipped (audio language in
SKIP_IF_AUDIO_LANGUAGES, target subs already exist, etc.) vanished into
the void — the UI showed "submitted" then nothing in queue. Silent fails.

Now we merge:
- LIVE from subgen: processing + queued (as today)
- HISTORY from subarr scan_store: every submission in the last `history_window_s`
  seconds, with per-path status + reason (skipped / error / ok / done).
The frontend renders sections: Processing · Queued · Issues · Recently done.

Per-row actions:
- POST /api/queue/requeue            — resubmit a path (canonical) to subgen
- DELETE /api/queue/scan/{scan_id}   — drop one scan from history
- POST /api/queue/clear              — bulk-purge by status (done/error/skipped)
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import subgen_pool, subgen_workers
from ..audio_lang_store import resolve_audio_language_override
from ..config import settings
from ..log_safe import scrub
from ..paths import PathOutsideRootError, canonical_to_fs, library_label, match_subgen_path
from ..scan_runner import batch_reply_is_no_audio, valid_skip_reasons
from ..scan_store import (
    PATH_STATUS_EMPTY,
    PATH_STATUS_ERROR,
    PATH_STATUS_HANDED_OFF,
    PATH_STATUS_OK,
    PATH_STATUS_ORPHANED,
    PATH_STATUS_RUNNING,
    PATH_STATUS_SKIPPED,
    SCAN_STATUS_DONE,
    SCAN_STATUS_ERROR,
)
from ..subgen_client import SubgenUnavailable

router = APIRouter(prefix="/api", tags=["queue"])
log = logging.getLogger(__name__)

# How far back to look in scan_store when building the history view.
# 24h captures a full day's submissions without dragging in noise.
_DEFAULT_HISTORY_WINDOW_S = 24 * 3600

# Subtitle sidecar extensions subgen treats as an already-existing subtitle.
# Mirrors has_external_subtitle_in_language() in subgen_patched.py — a file
# subgen skipped because ANY of these sits next to it (not only .srt) was
# previously mislabeled 'unknown' (#89). Kept in sync with subgen's set.
# [#458] This list DELIBERATELY still contains the image-sidecar extensions
# .idx, .pgs and .sub. It is not a coverage judgement -- it is a MIRROR of
# subgen's has_external_subtitle_in_language(), used only to explain why subgen
# already skipped a file. Dropping them here would not stop a single skip; it
# would just make subarr unable to explain one, pushing it into the noisy
# 'unknown' bucket (#89). Whether a bitmap sidecar SHOULD cause a skip is a
# subgen-side decision -- change it there first, then update this mirror in
# lockstep. See media_probe.IMAGE_SUBTITLE_CODECS for the coverage judgement.
_SUBTITLE_SIDECAR_EXTS = (
    ".srt",
    ".vtt",
    ".sub",
    ".ass",
    ".ssa",
    ".idx",
    ".sbv",
    ".pgs",
    ".ttml",
    ".lrc",
)


def match_progress(processing_path: str, progress_map: dict[str, dict]) -> dict | None:
    """Find a progress entry whose bracket-name is a prefix of the
    processing task's basename. Subgen left-truncates names ≥ ~38 chars
    by replacing the tail with '..', so we compare against the bare
    bracket text (already stripped of trailing dots in the regex)."""
    basename = os.path.basename(processing_path)
    if not basename or not progress_map:
        return None
    if basename in progress_map:
        return progress_map[basename]
    for name, prog in progress_map.items():
        if basename.startswith(name):
            return prog
    return None


def _infer_skip_reason(canonical_path: str) -> str:
    """Best-effort disambiguation of subgen's single 'skipped' counter.

    subgen /batch returns one integer for 'skipped' regardless of which
    should_skip_file branch fired (target sub exists, SKIP_IF_AUDIO_LANGUAGES,
    internal sub language match, lrc exists, etc.). The per-file reason
    only appears in subgen's logs. Until subgen emits a per-reason
    breakdown (subgen-side patch — out of scope here), we infer the most
    common case heuristically: if a recognized subtitle sidecar sits next
    to the video file the user submitted, classify as 'sub_exists'.
    Otherwise 'unknown' (most often audio_lang, but other branches are
    possible).

    The sidecar match covers every extension subgen's
    has_external_subtitle_in_language() recognizes (see
    _SUBTITLE_SIDECAR_EXTS), not just .srt — a skip caused by an existing
    .ass/.vtt/etc. sidecar is just as much "sub already exists" and should
    not land in the noisy 'unknown' bucket (#89).

    NOTE: subgen ALSO skips on EMBEDDED (internal) subtitles and on
    SKIP_IF_AUDIO_LANGUAGES. Detecting either requires opening/probing the
    media container — a signal this function does not have (the scan_store
    PathResult it's derived from carries only path/status/error, no
    audio_langs or embedded-sub flags). Those remain 'unknown' here; see
    the follow-up note in the PR for wiring probe data through.

    Returns 'sub_exists' | 'audio_lang' | 'unknown'. 'audio_lang' is
    reserved for a future subgen-side patch; today this helper never
    returns it.
    """
    try:
        fs_path = canonical_to_fs(canonical_path)
    except (PathOutsideRootError, OSError):
        return "unknown"
    # canonical_path may point at a directory (season folder) or a single
    # file. For a directory we can't cheaply pick THE file subgen tripped
    # on, so we conservatively report 'unknown'.
    if not fs_path.is_file():
        return "unknown"
    parent = fs_path.parent
    stem = fs_path.stem
    if not parent.is_dir():
        return "unknown"
    try:
        for sibling in parent.iterdir():
            if not sibling.is_file():
                continue
            name = sibling.name
            # Match `<stem>.<ext>`, `<stem>.<lang>.<ext>`,
            # `<stem>.<lang>.<flag>.<ext>` for any subtitle sidecar ext.
            if name.startswith(stem + ".") and name.lower().endswith(_SUBTITLE_SIDECAR_EXTS):
                return "sub_exists"
    except OSError:
        return "unknown"
    return "unknown"


# #669: the exact skip rules subarr-subgen v4.40 can name in /batch's
# `skip_reasons`, each as (phrase, label, detail, benign). `unknown` is not
# here: it means subgen recorded no rule at all.
_SKIP_REASON_TEXT: dict[str, tuple[str, str, str, bool]] = {
    "internal_sub": (
        "sub embedded in file",
        "sub embedded in file",
        (
            "the file already carries a subtitle track in the target language, so subgen had nothing "
            "to do. Not an issue."
        ),
        True,
    ),
    "external_sub": (
        "sub already on disk",
        "sub already exists",
        "a matching subtitle is already on disk, so subgen had nothing to do. Not an issue.",
        True,
    ),
    "named_sub": (
        "named sub already on disk",
        "sub already exists",
        (
            "a subtitle named for SUBTITLE_LANGUAGE_NAME is already on disk, so subgen had nothing "
            "to do. Not an issue."
        ),
        True,
    ),
    "output_exists": (
        "subgen's subtitle already on disk",
        "sub already exists",
        "the subtitle subgen would write is already on disk, so subgen had nothing to do. Not an issue.",
        True,
    ),
    "internal_sub_configured": (
        "embedded sub in the skip-if language",
        "sub embedded in file",
        (
            "the file carries an embedded subtitle in the SKIP_IF_INTERNAL_SUBTITLES_LANGUAGE "
            "language, so subgen skipped it as set. Not an issue."
        ),
        True,
    ),
    "lrc_exists": (
        "lyrics already on disk",
        "lyrics already exist",
        "an .lrc file is already beside this audio file, so subgen had nothing to do. Not an issue.",
        True,
    ),
    "audio_lang": (
        "audio language on the skip list",
        "skipped: audio language",
        (
            "the audio language is on this subgen's SKIP_IF_AUDIO_LANGUAGES list. If the audio is "
            "really another language, verify it in Review and requeue."
        ),
        False,
    ),
    "no_preferred_audio": (
        "no preferred audio track",
        "skipped: no preferred audio",
        "no audio track matches PREFERRED_AUDIO_LANGUAGES, and LIMIT_TO_PREFERRED_AUDIO_LANGUAGE is on.",
        False,
    ),
    "unknown_language": (
        "audio language unknown",
        "skipped: audio language unknown",
        "the audio track has no language tag, and SKIP_UNKNOWN_LANGUAGE is on.",
        False,
    ),
    "unknown_language_has_subs": (
        "audio language unknown and subs present",
        "skipped: audio language unknown",
        (
            "the audio track has no language tag, the file has embedded subtitles, and "
            "SKIP_IF_NO_LANGUAGE_BUT_SUBTITLES_EXIST is on."
        ),
        False,
    ),
    "skip_sub_language": (
        "embedded sub language on the skip list",
        "skipped: subtitle language",
        "the file has an embedded subtitle in a language on SKIP_SUBTITLE_LANGUAGES.",
        False,
    ),
}


def _explain_skip_reasons(body) -> dict | None:
    """Name the skip rule(s) a subgen /batch reply reports (#669), or None when
    the reply carries no usable `skip_reasons`."""
    valid = valid_skip_reasons(body)
    if not valid:
        return None
    if len(valid) == 1:
        ((reason, _count),) = valid.items()
        entry = _SKIP_REASON_TEXT.get(reason)
        if entry is None:
            return None
        _phrase, label, detail, benign = entry
        return {
            "category": "skipped",
            "label": label,
            "detail": detail,
            "skip_reason": "sub_exists" if benign else reason,
        }
    total = sum(valid.values())
    ordered = sorted(valid.items(), key=lambda item: (-item[1], item[0]))
    parts = []
    for reason, count in ordered:
        entry = _SKIP_REASON_TEXT.get(reason)
        if entry is not None:
            phrase = entry[0]
        elif reason == "unknown":
            phrase = "reason not reported"
        else:
            phrase = reason
        parts.append(f"{count} {phrase}")
    breakdown = ", ".join(parts)
    if all(_SKIP_REASON_TEXT.get(reason, (None, None, None, False))[3] for reason in valid):
        return {
            "category": "skipped",
            "label": "sub already exists",
            "detail": f"subgen skipped {total}: {breakdown}. Not an issue.",
            "skip_reason": "sub_exists",
        }
    needs_attention = [
        reason for reason in valid if reason not in _SKIP_REASON_TEXT or not _SKIP_REASON_TEXT[reason][3]
    ]
    skip_reason = "unknown"
    if len(needs_attention) == 1 and needs_attention[0] in _SKIP_REASON_TEXT:
        skip_reason = needs_attention[0]
    return {
        "category": "skipped",
        "label": "skipped",
        "detail": f"subgen skipped {total}: {breakdown}.",
        "skip_reason": skip_reason,
    }


def _path_outcome_chip(
    status: str,
    body: dict | None,
    error: str | None,
    canonical_path: str | None = None,
    completed_paths: set[str] | None = None,
    no_output_paths: set[str] | None = None,
    explain_skip: Callable[[str], dict | None] | None = None,
) -> dict:
    """Derive a single 'outcome' shape per scan path for the UI:
    {category, label, detail, skip_reason?}.

    skip_reason is set only when category == 'skipped' and is one of
    'sub_exists' | 'audio_lang' | 'unknown'. The frontend uses it to
    pick chip colour (info-gray for sub_exists — that's not really an
    issue) vs. warn-amber (unknown — the user may want to verify their
    audio-lang skip list).
    """
    if status == PATH_STATUS_RUNNING:
        return {"category": "running", "label": "running", "detail": "scan_runner forwarding to subgen"}
    if status == PATH_STATUS_OK:
        queued = (body or {}).get("queued", 0) if isinstance(body, dict) else 0
        if no_output_paths and canonical_path in no_output_paths:
            # #545: subgen finished and no subtitle exists. Not "completed".
            from ..provenance import NO_OUTPUT_COOLDOWN_S

            return {
                "category": "error",
                "label": "no subtitle",
                "detail": (
                    "subgen finished without writing a subtitle, usually because the audio has no "
                    f"speech. Auto-queue and backfill hold this file back for {NO_OUTPUT_COOLDOWN_S // 86400} "
                    "days; queue it by hand to retry."
                ),
            }
        if completed_paths is not None and canonical_path in completed_paths:
            # #346: subgen finished this one (completion-watcher recorded it in
            # provenance) — show the final state, not the stale "queued at
            # hand-off" label that lingers in Recently-done.
            return {
                "category": "ok",
                "label": "completed",
                "detail": "transcribed — subtitle written",
            }
        return {
            "category": "ok",
            "label": "queued",
            "detail": f"subgen queued {queued}" if queued else "subgen accepted",
        }
    if status == PATH_STATUS_SKIPPED:
        if batch_reply_is_no_audio(body):
            return {
                "category": "skipped",
                "label": "no audio",
                "detail": "subgen found the file but it has no audio track, so there is nothing to transcribe.",
                "skip_reason": "no_audio",
            }
        structured = _explain_skip_reasons(body)
        if structured is not None:
            valid = valid_skip_reasons(body)
            if list(valid) == ["audio_lang"] and explain_skip is not None and canonical_path:
                try:
                    explained = explain_skip(canonical_path)
                except Exception:  # noqa: BLE001 - never break the Queue page
                    explained = None
                if explained:
                    return {"category": "skipped", **explained}
            return structured
        skip_reason = _infer_skip_reason(canonical_path) if canonical_path else "unknown"
        explained = None
        if skip_reason != "sub_exists" and explain_skip is not None and canonical_path:
            # #569: name an audio-language skip from the file's tag, subgen's
            # skip list and the user's verdict, instead of "reason not in
            # /batch response". Best-effort: any failure keeps the old text.
            try:
                explained = explain_skip(canonical_path)
            except Exception:  # noqa: BLE001 - never break the Queue page
                explained = None
        if explained:
            return {"category": "skipped", **explained}
        if skip_reason == "sub_exists":
            label = "sub already exists"
            detail = "matching .srt already on disk — subgen had nothing to do. Not an issue."
        else:
            label = "skipped"
            detail = (
                error
                or "subgen walked but queued nothing — likely "
                "audio-language match. Check your skip-language "
                "list if this surprised you."
            )
        return {"category": "skipped", "label": label, "detail": detail, "skip_reason": skip_reason}
    if status == PATH_STATUS_ERROR:
        if (error or "").strip().lower() == "cancelled":
            # A scan interrupted (subarr restarted / shut down mid-flight) — NOT a
            # subgen failure. Route to Recently-done as a benign "interrupted"
            # (skip_reason keeps it out of the "silent fails" Issues bucket); the
            # work re-surfaces as a coverage gap if still needed.
            return {
                "category": "skipped",
                "label": "interrupted",
                "detail": "scan was interrupted (subarr restarted) — re-queue if still needed",
                "skip_reason": "interrupted",
            }
        return {"category": "error", "label": "failed", "detail": error or "submission errored"}
    if status == PATH_STATUS_ORPHANED:
        # #229 phase 2: subgen restarted between subarr's accept and the
        # .srt landing on disk. Surface in its own category so the Queue
        # UI can route to a "Lost on restart" bucket and show a prominent
        # requeue button rather than burying these in Recently-done.
        return {
            "category": "orphaned",
            "label": "lost on restart",
            "detail": error or "subgen restarted before transcription completed",
        }
    if status == PATH_STATUS_EMPTY:
        # subgen returned 404 / walked == 0 — the file is no longer on disk
        # (deleted or moved after it was queued). An expected terminal outcome,
        # not an error; surface it as a skip so it doesn't vanish silently.
        return {
            "category": "skipped",
            "label": "file removed",
            "detail": "file is no longer on disk — nothing to transcribe, dropped from the queue",
            # #346 follow-up: a benign terminal outcome, not a fail. The
            # skip_reason routes it to Recently-done (neutral) rather than the
            # "Issues — silent fails" bucket, alongside sub_exists.
            "skip_reason": "file_removed",
        }
    if status == PATH_STATUS_HANDED_OFF:
        # #674: a dead worker's job was handed back to the pending queue, not
        # lost and not done.
        return {
            "category": "handed_off",
            "label": "handed off",
            "detail": error
            or "taken off a subgen worker that went offline; the job went back to the pending queue",
        }
    return {"category": "pending", "label": status, "detail": ""}


# ─── #336: history view stale-while-revalidate cache ─────────────────────────
# Building the history view does a NAS iterdir()+stat per SKIPPED row (see
# _infer_skip_reason) — seconds of filesystem I/O over a network mount. It was
# rebuilt on every /api/queue poll AND every page load, so switching to the
# Queue page blocked on it. Serve the last-built view instantly; refresh in the
# background when older than the TTL. Only a truly cold cache pays the cost.
_HIST_TTL_S = 5.0


def _hist_cache(state) -> dict:
    """Per-app history cache (on app.state, so test apps don't share one)."""
    c = getattr(state, "_queue_hist_cache", None)
    if c is None:
        c = {"key": None, "built_at": 0.0, "history": [], "counts": {}, "refreshing": False}
        state._queue_hist_cache = c
    return c


# #564: attempts whose failure a later attempt at the same file supersedes.
# #674: a handed-off row is dropped the same way.
_SUPERSEDABLE_STATUSES = frozenset(
    {PATH_STATUS_SKIPPED, PATH_STATUS_ERROR, PATH_STATUS_ORPHANED, PATH_STATUS_HANDED_OFF}
)


def _build_history_view(
    scans: list,
    live_paths: set,
    completed_paths: set | None = None,
    no_output_paths: set | None = None,
    active_paths: dict[str, float] | None = None,
    explain_skip: Callable[[str], dict | None] | None = None,
    worker_names: dict[str, str] | None = None,
) -> tuple[list[dict], dict]:
    """Flatten scans → per-path outcome rows + category counts. Pure (no app
    state) so it can run in a worker thread and be cached. The expensive bit is
    _path_outcome_chip → _infer_skip_reason (filesystem) for skipped rows.

    `completed_paths` (canonical paths subgen finished) relabels OK rows from
    'queued' → 'completed' (#346).

    #564: each file is judged by its LATEST attempt. An older skipped, errored
    or orphaned row is dropped when the same path has a newer attempt, or when a
    retry is waiting in subarr's pending queue or running in subgen
    (`live_paths`, basenames). `active_paths` maps canonical path -> when that
    pending job was queued; it only supersedes a failure it was queued AFTER,
    because the feeder writes a job's own scan row after queueing it and a
    submitted job can outlive its failure by up to the orphan grace. The newest
    row that is shown carries `retries` = how many such rows it replaced. Older
    successful rows are kept.

    #674 / #679: `worker_names` (id -> name) is passed only for a multi-worker
    pool; when it is None rows are exactly as before. With it, every row gains
    worker_id/worker_name (a removed worker shows its id as the name) and a
    handed_off row also gains handed_off_from_name."""
    history: list[dict] = []
    counts = {"ok": 0, "skipped": 0, "error": 0, "running": 0, "orphaned": 0}
    active = active_paths or {}
    # path -> the newest row emitted for it (None when that attempt is shown in
    # the live section instead of history).
    newest: dict[str, dict | None] = {}
    ordered = sorted(scans, key=lambda sc: sc.created_at or 0.0, reverse=True)
    for scan in ordered:
        for r in scan.results:
            basename = os.path.basename(r.path)
            if r.status in _SUPERSEDABLE_STATUSES:
                if r.path in newest:
                    shown = newest[r.path]
                    if shown is not None:
                        shown["retries"] = shown.get("retries", 0) + 1
                    continue
                queued_at = active.get(r.path)
                retry_waiting = queued_at is not None and queued_at > (scan.created_at or 0.0)
                if retry_waiting or basename in live_paths:
                    newest[r.path] = None
                    continue
            # Skip if this path is currently live in subgen — already shown in
            # the processing/queued section (covers a running scan_store row and
            # a just-submitted OK row). Skipped/error/orphaned are kept.
            if basename in live_paths and r.status in (PATH_STATUS_RUNNING, PATH_STATUS_OK):
                newest.setdefault(r.path, None)
                continue
            outcome = _path_outcome_chip(
                r.status,
                r.subgen_body,
                r.error,
                canonical_path=r.path,
                completed_paths=completed_paths,
                no_output_paths=no_output_paths,
                explain_skip=explain_skip,
            )
            cat = outcome["category"]
            if cat in counts:
                counts[cat] += 1
            row = {
                "scan_id": scan.id,
                "created_at": scan.created_at,
                "scan_status": scan.status,
                "path": r.path,
                "outcome": outcome,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "subgen_status_code": r.subgen_status_code,
                # #378: library provenance for the history row (canonical
                # path; fail-soft to library 0 — no chip on single-library).
                "library": library_label(r.path),
            }
            if worker_names is not None:
                # #674 / #679: worker-aware history rows only in a multi pool.
                wid = subgen_workers.owner_worker_id(r.worker_id)
                wname = worker_names.get(wid, wid)
                row["worker_id"] = wid
                row["worker_name"] = wname
                if r.status == PATH_STATUS_HANDED_OFF:
                    row["handed_off_from_name"] = wname
            history.append(row)
            newest.setdefault(r.path, row)
    return history, counts


def _skip_explainer(request: Request) -> Callable[[str], dict | None]:
    """#569: bind the audio-language skip explainer to this app's verdicts,
    probe cache and connected subgen's capabilities."""
    from ..submission_language import explain_audio_language_skip, explain_embedded_subtitle_skip

    state = request.app.state
    store = getattr(state, "audio_lang", None)
    caps = getattr(state, "subgen_caps", None)
    probe_store = getattr(state, "probe_store", None)
    return lambda canonical: (
        explain_embedded_subtitle_skip(canonical, caps=caps, probe_store=probe_store)
        or explain_audio_language_skip(canonical, store=store, caps=caps, probe_store=probe_store)
    )


def _subgen_library_prefixes() -> tuple[str, ...]:
    """Subgen path prefixes for every configured library, each ending in ``/``.

    The default ``SUBGEN_MEDIA_PREFIX`` is library 0. Extra libraries carry
    their own ``subgen_prefix`` (for example ``/tv`` beside ``/movies``). A
    trailing slash keeps ``/media`` from also matching ``/media2``.
    """
    raws = [lib.subgen_prefix for lib in settings.libraries] or [settings.subgen_media_prefix]
    prefixes: list[str] = []
    seen: set[str] = set()
    for raw in raws:
        text = (raw or "").strip()
        if not text:
            continue
        prefix = "/" if text == "/" else text.rstrip("/") + "/"
        if prefix not in seen:
            seen.add(prefix)
            prefixes.append(prefix)
    return tuple(prefixes)


def _is_library_job(task: object, prefixes: tuple[str, ...]) -> bool:
    """True for a Subgen job whose path sits under a configured library.

    Tuning Lab sweeps upload audio to a temp path outside every library
    prefix, so they stay off the main queue.
    """
    if not isinstance(task, dict):
        return False
    path = task.get("path")
    if not isinstance(path, str):
        return False
    return any(path.startswith(prefix) for prefix in prefixes)


def _pending_active_paths(request: Request) -> dict[str, float]:
    """#564: canonical path -> when its waiting or submitted job was queued.
    Best-effort: a missing or failing queue just means nothing is superseded."""
    pending = getattr(request.app.state, "pending_queue", None)
    if pending is None:
        return {}
    try:
        return pending.active_queued_at()
    except Exception as e:  # noqa: BLE001 - history must still render
        log.debug("pending active_queued_at failed: %s", e)
        return {}


def _invalidate_history_cache(state) -> None:
    """#564: force the next GET /api/queue to rebuild, so a requeue or delete is
    reflected on the refetch that follows it rather than 5 s later."""
    c = _hist_cache(state)
    c["key"] = None
    c["built_at"] = 0.0


async def _refresh_history_cache(request: Request, history_window_s: int, cache_key: tuple) -> None:
    """Background rebuild of the history cache. Single-flight via the cache's
    own `refreshing` flag (per-app)."""
    c = _hist_cache(request.app.state)
    if c["refreshing"]:
        return
    c["refreshing"] = True
    try:
        store = request.app.state.scans
        since = time.time() - history_window_s
        scans = store.list_recent(since_epoch=since, limit=500)
        live_paths: set[str] = set()
        worker_names: dict[str, str] | None = None
        subgen = request.app.state.subgen
        if subgen_pool.is_multi_pool(subgen):
            # #674 / #679: dedup against every worker's items.
            worker_names = {w.id: w.name for w in subgen.workers}
            try:
                entries = await subgen.queue_all()
                for entry in entries:
                    q = entry.queue
                    if not isinstance(q, dict):
                        continue
                    for t in (q.get("processing") or []) + (q.get("queued") or []):
                        if isinstance(t, dict) and t.get("path"):
                            live_paths.add(os.path.basename(t["path"]))
            except Exception:  # nosec B110 — best-effort dedup; stale is fine
                pass
        else:
            try:
                q = await request.app.state.subgen.queue()
                for t in (q.get("processing") or []) + (q.get("queued") or []):
                    if isinstance(t, dict) and t.get("path"):
                        live_paths.add(os.path.basename(t["path"]))
            except Exception:  # nosec B110 — best-effort dedup; stale is fine
                pass
        completed_paths = await asyncio.to_thread(request.app.state.provenance.completed_paths_since, since)
        no_output_paths = await asyncio.to_thread(request.app.state.provenance.no_output_paths_since, since)
        active_paths = await asyncio.to_thread(_pending_active_paths, request)
        history, counts = await asyncio.to_thread(
            _build_history_view,
            scans,
            live_paths,
            completed_paths,
            no_output_paths,
            active_paths,
            _skip_explainer(request),
            worker_names,
        )
        c.update(key=cache_key, built_at=time.time(), history=history, counts=counts)
    except Exception as e:
        log.debug("history cache refresh failed: %s", e)
    finally:
        c["refreshing"] = False


def _multi_queue_items(queue_body: dict, worker) -> tuple[list[dict], list[dict]]:
    """The kept processing/queued items of one worker's /queue body (#674, #679).

    Copies each kept item so the worker's own subgen path stays the cancel key,
    and adds worker_id/worker_name. A path must map onto a library THAT worker
    mounts (per-worker path_overrides); when no library is configured, fall
    back to the configured library prefixes.
    """
    kept_lists: list[list[dict]] = []
    for key in ("processing", "queued"):
        raw = queue_body.get(key)
        if not isinstance(raw, (list, tuple)):
            raw = []
        kept: list[dict] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if not isinstance(path, str):
                continue
            if settings.libraries:
                if match_subgen_path(path, worker) is None:
                    continue
            elif not _is_library_job(item, _subgen_library_prefixes()):
                continue
            copy = dict(item)
            copy["worker_id"] = worker.id
            copy["worker_name"] = worker.name
            kept.append(copy)
        kept_lists.append(kept)
    return kept_lists[0], kept_lists[1]


async def _get_queue_multi(
    request: Request,
    pool,
    docker_ops,
    history_window_s: int,
    worker_id: str | None,
) -> dict:
    """#674 / #679: GET /api/queue over a multi-worker pool.

    Only reached when subgen_pool.is_multi_pool(pool) is true; the single-worker
    path in get_queue stays exactly as it was.
    """
    if worker_id is not None:
        try:
            pool.worker(worker_id)
        except KeyError:
            raise HTTPException(404, detail="unknown worker")

    entries = await pool.queue_all()
    processing: list[dict] = []
    queued: list[dict] = []
    worker_errors: dict[str, str] = {}
    considered = 0
    live_paths: set[str] = set()
    for entry in entries:
        q = entry.queue
        if not isinstance(q, dict):
            if worker_id is None or entry.worker_id == worker_id:
                considered += 1
                worker_errors[entry.worker_id] = entry.error or "unreadable"
            continue
        # History dedup covers every worker's items, whatever ?worker_id says.
        for key in ("processing", "queued"):
            raw = q.get(key)
            if isinstance(raw, (list, tuple)):
                for t in raw:
                    if isinstance(t, dict) and t.get("path"):
                        live_paths.add(os.path.basename(t["path"]))
        if worker_id is not None and entry.worker_id != worker_id:
            continue
        considered += 1
        worker = pool.worker(entry.worker_id)
        proc, queued_items = _multi_queue_items(q, worker)
        processing.extend(proc)
        queued.extend(queued_items)

    # Progress only for the primary worker's items: the docker log read is the
    # primary's container. Matching is restricted to primary items too.
    primary_id = subgen_workers.PRIMARY_ID
    primary_processing = [t for t in processing if t.get("worker_id") == primary_id]
    if primary_processing:
        progress_map = await docker_ops.recent_progress(tail=80)
        if progress_map:
            for task in primary_processing:
                prog = match_progress(task.get("path", ""), progress_map)
                if prog is not None:
                    task["progress"] = prog

    live: dict = {
        "processing": processing,
        "queued": queued,
        "processing_count": len(processing),
        "queued_count": len(queued),
    }
    if worker_errors:
        live["worker_errors"] = worker_errors
        if considered and len(worker_errors) == considered:
            live["subgen_error"] = next(iter(worker_errors.values()))

    names = tuple((w.id, w.name) for w in pool.workers)
    cache_key = (history_window_s, names)
    worker_names = {w.id: w.name for w in pool.workers}
    now = time.time()
    c = _hist_cache(request.app.state)
    if c["key"] == cache_key and c["built_at"] > 0:
        history = c["history"]
        counts = c["counts"]
        if now - c["built_at"] >= _HIST_TTL_S:
            asyncio.create_task(_refresh_history_cache(request, history_window_s, cache_key))
    else:
        # Cold cache — build synchronously this once, reusing the items already
        # read from every worker for the dedup set.
        store = request.app.state.scans
        since = now - history_window_s
        scans = store.list_recent(since_epoch=since, limit=500)
        completed_paths = await asyncio.to_thread(request.app.state.provenance.completed_paths_since, since)
        no_output_paths = await asyncio.to_thread(request.app.state.provenance.no_output_paths_since, since)
        active_paths = await asyncio.to_thread(_pending_active_paths, request)
        history, counts = await asyncio.to_thread(
            _build_history_view,
            scans,
            live_paths,
            completed_paths,
            no_output_paths,
            active_paths,
            _skip_explainer(request),
            worker_names,
        )
        c.update(key=cache_key, built_at=now, history=history, counts=counts)

    arena = getattr(request.app.state, "arena", None)
    arena_active = arena.inflight_count() if arena is not None else 0

    return {
        **live,
        "history": history,
        "history_counts": counts,
        "history_window_s": history_window_s,
        "arena_active": arena_active,
    }


@router.get("/queue")
async def get_queue(
    request: Request,
    history_window_s: int = _DEFAULT_HISTORY_WINDOW_S,
    worker_id: str | None = None,
) -> dict:
    """Featured Queue: live subgen + recent subarr scan history merged.

    Response shape:
    {
      "processing": [...subgen processing with progress merged...],
      "queued":     [...subgen queued...],
      "processing_count": int,
      "queued_count":     int,
      # New in v1.1.1:
      "history": [
        {
          "scan_id": str, "created_at": float, "scan_status": str,
          "path": str, "outcome": {category,label,detail},
          "started_at": float|null, "finished_at": float|null,
          "subgen_status_code": int|null,
        },
        ...
      ],
      "history_counts": {"ok": int, "skipped": int, "error": int, "running": int},
    }
    """
    client = request.app.state.subgen
    docker_ops = request.app.state.docker

    # #674 / #679: a multi-worker pool gets the worker-aware view. With one
    # worker (or a bare client) everything below is today's code and today's
    # JSON, byte for byte; the worker_id param is ignored there.
    if subgen_pool.is_multi_pool(client):
        return await _get_queue_multi(request, client, docker_ops, history_window_s, worker_id)

    # LIVE (subgen). Soft-fail: if subgen is down, history is still useful.
    live: dict = {"processing": [], "queued": [], "processing_count": 0, "queued_count": 0}
    try:
        q = await client.queue()
        live.update(q)
    except SubgenUnavailable as e:
        log.warning("subgen unreachable; serving history-only queue view: %s", e)
        live["subgen_error"] = str(e)

    # Tuning-lab arena sweeps run through subgen via /asr UPLOAD mode, so they
    # surface in subgen's /queue with a subgen-side temp upload path (not a
    # library path). They belong to the Tuning Lab, not the main queue —
    # without this filter the sidebar counted a sweep ("1 running") that the
    # queue page never rendered, so the count and the list disagreed. Match
    # every configured library prefix, not only the default one: a second
    # library at /tv is a real job even when SUBGEN_MEDIA_PREFIX is /movies.
    # Drop non-library jobs from BOTH the lists and the counts so they stay
    # in sync.
    prefixes = _subgen_library_prefixes()
    live["processing"] = [t for t in (live.get("processing") or []) if _is_library_job(t, prefixes)]
    live["queued"] = [t for t in (live.get("queued") or []) if _is_library_job(t, prefixes)]
    live["processing_count"] = len(live["processing"])
    live["queued_count"] = len(live["queued"])

    # Only pull subgen's progress logs when something is actually transcribing.
    # recent_progress() is a docker logs read (slow over the socket proxy) — with
    # nothing processing there's no progress to merge, so skip the cost. This is
    # the common idle case; fetching it unconditionally made every /api/queue
    # poll pay ~2s for nothing (dogfood 2026-06-20).
    if live["processing"]:
        progress_map = await docker_ops.recent_progress(tail=80)
        if progress_map:
            for task in live["processing"]:
                prog = match_progress(task.get("path", ""), progress_map)
                if prog is not None:
                    task["progress"] = prog

    # HISTORY (subarr scan_store), stale-while-revalidate (#336). The build does
    # NAS filesystem I/O per skipped row (_infer_skip_reason), so serve the
    # last-built view instantly and rebuild in the background once stale — only a
    # cold cache blocks the response. The 24h/500-row build was previously paid
    # on every poll AND every page switch, which is why the Queue page was slow.
    cache_key = (history_window_s,)
    now = time.time()
    c = _hist_cache(request.app.state)
    if c["key"] == cache_key and c["built_at"] > 0:
        history = c["history"]
        counts = c["counts"]
        if now - c["built_at"] >= _HIST_TTL_S:
            asyncio.create_task(_refresh_history_cache(request, history_window_s, cache_key))
    else:
        # Cold cache — build synchronously this once (reuse the already-fetched
        # live queue for the dedup set, no extra subgen call).
        store = request.app.state.scans
        since = now - history_window_s
        scans = store.list_recent(since_epoch=since, limit=500)
        live_paths: set[str] = set()
        for t in (live.get("processing") or []) + (live.get("queued") or []):
            if isinstance(t, dict) and t.get("path"):
                live_paths.add(os.path.basename(t["path"]))
        completed_paths = await asyncio.to_thread(request.app.state.provenance.completed_paths_since, since)
        no_output_paths = await asyncio.to_thread(request.app.state.provenance.no_output_paths_since, since)
        active_paths = await asyncio.to_thread(_pending_active_paths, request)
        history, counts = await asyncio.to_thread(
            _build_history_view,
            scans,
            live_paths,
            completed_paths,
            no_output_paths,
            active_paths,
            _skip_explainer(request),
        )
        c.update(key=cache_key, built_at=now, history=history, counts=counts)

    # Count of arena sweeps actively transcribing (running /asr) — NOT sweeps
    # parked in waiting_for_capacity (those hold no GPU slot, so the "using a
    # slot" indicator stays silent until they actually start). A waiting sweep is
    # surfaced on its own Tuning-Lab card, not here.
    arena = getattr(request.app.state, "arena", None)
    arena_active = arena.inflight_count() if arena is not None else 0

    return {
        **live,
        "history": history,
        "history_counts": counts,
        "history_window_s": history_window_s,
        "arena_active": arena_active,
    }


# ─── subgen push completion (#87) ────────────────────────────────────────


class SubgenCompletedWebhook(BaseModel):
    """Payload subgen POSTs to WEBHOOK_URL_COMPLETED on task finish.

    Verified against subgen_patched.send_completion_webhook (2026-06):
      { "event": "transcribed"|"translated"|...,
        "file":     "/media/TV/Show/file.mkv",   # subgen-space abs path
        "subtitle": "/media/TV/Show/file.en.srt",
        "language": "en" }

    `file` is the only field we strictly need (it keys the provenance
    ledger after prefix-stripping). Everything else is accepted + logged
    so a future subgen field never 422s the hook. extra="allow" keeps
    unknown keys visible for logging without breaking validation.
    """

    model_config = {"extra": "allow"}

    file: str | None = None
    subtitle: str | None = None
    event: str | None = None
    language: str | None = None


@router.post("/subgen/webhook/completed")
async def subgen_webhook_completed(
    payload: SubgenCompletedWebhook,
    request: Request,
) -> dict:
    """Push-based completion receiver (#87) — the low-latency alternative
    to polling subgen's /queue. Operators point subgen's
    WEBHOOK_URL_COMPLETED at this endpoint; subgen POSTs here the instant a
    transcribe/translate finishes, and we run the SAME completion flow the
    polling watcher uses (mark provenance completed → Bazarr write-back →
    Plex partial-scan). Polling stays running as the fallback for vanilla
    subgen setups that haven't configured the webhook.

    Reuses CompletionWatcher.complete_by_canonical so the battle-tested
    Bazarr/Plex logic lives in exactly one place. Idempotent: if polling
    already completed the entry, this is a benign no-op (matched=0).
    """
    from ..config import settings as _settings

    if not _settings.subgen_webhook_enabled:
        # Operator opted out of push; tell subgen we received it so it
        # doesn't log a delivery failure, but do nothing (polling drives).
        return {"accepted": False, "reason": "webhook disabled", "matched": 0}

    if not payload.file:
        raise HTTPException(400, detail="payload missing 'file'")

    # Log any fields beyond the documented shape so a subgen change is
    # discoverable rather than silently dropped.
    known = {"file", "subtitle", "event", "language"}
    extra = {k: v for k, v in payload.model_dump().items() if k not in known}
    if extra:
        log.info("subgen completion webhook carried unknown fields: %s", extra)

    from .. import pending_feeder

    pool = getattr(request.app.state, "subgen", None)
    watcher = request.app.state.watcher
    # #674 / #679: a multi-worker pool resolves the worker that sent the
    # webhook and cancels duplicates still queued on the others. The
    # single-worker path below stays byte-identical to today's code (D3).
    if pending_feeder._is_pool_aware(pool) and subgen_pool.is_multi_pool(pool):
        return await _subgen_webhook_completed_multi(payload, request, pool, watcher)

    from ..paths import subgen_to_canonical

    canonical = subgen_to_canonical(payload.file)
    watcher = request.app.state.watcher
    matched = await watcher.complete_by_canonical(canonical)
    log.info(
        "subgen completion webhook: event=%s file=%s canonical=%s matched=%d",
        scrub(payload.event),  # webhook fields are untrusted (no auth by default)
        scrub(payload.file),
        scrub(canonical),
        matched,
    )
    return {
        "accepted": True,
        "canonical_path": canonical,
        "event": payload.event,
        "matched": matched,
    }


async def _subgen_webhook_completed_multi(payload, request: Request, pool, watcher) -> dict:
    """#674 / #679: completion webhook against a multi-worker pool.

    The webhook payload names the file in the reporting worker's path space;
    several workers can map it to the same canonical path. We complete only
    when exactly one canonical candidate still has an open ledger entry, and
    only when its subtitle is actually on disk (a webhook can race the
    sidecar). After completing, any duplicate still in another worker's
    "queued" list is cancelled when that worker advertises queue_cancel.
    """
    from .. import paths as paths_mod

    candidates: list[str] = []
    seen: set[str] = set()
    for worker in pool.enabled():
        if paths_mod.match_subgen_path(payload.file, worker) is None:
            continue
        canonical = paths_mod.subgen_to_canonical(payload.file, worker)
        if canonical not in seen:
            seen.add(canonical)
            candidates.append(canonical)

    provenance = request.app.state.provenance
    open_candidates: list[str] = []
    for c in candidates:
        if any(e.completed_at is None for e in provenance.query_by_path(c)):
            open_candidates.append(c)

    if len(open_candidates) == 1:
        canonical_path = open_candidates[0]
        matched = await watcher.complete_by_canonical(canonical_path, require_sidecar=True)
        if matched == 0:
            log.info(
                "subgen completion webhook: no subtitle on disk yet for %s (canonical %s); "
                "leaving the ledger open",
                scrub(payload.file),
                scrub(canonical_path),
            )
        else:
            for worker_id, queued_path in watcher.queued_duplicates(canonical_path):
                caps = pool.caps(worker_id)
                if not getattr(caps, "queue_cancel", False):
                    continue
                try:
                    await pool.queue_cancel(queued_path, worker_id=worker_id)
                except Exception as e:  # noqa: BLE001 — cancel is best-effort
                    log.warning(
                        "subgen completion webhook: duplicate cancel on worker %s failed for %s: %s",
                        worker_id,
                        queued_path,
                        e,
                    )
    else:
        log.info(
            "subgen completion webhook: %s has %d open candidate(s); not completing or cancelling",
            scrub(payload.file),
            len(open_candidates),
        )
        matched = 0
        canonical_path = candidates[0] if candidates else payload.file.strip("/")

    log.info(
        "subgen completion webhook: event=%s file=%s canonical=%s matched=%d",
        scrub(payload.event),  # webhook fields are untrusted (no auth by default)
        scrub(payload.file),
        scrub(canonical_path),
        matched,
    )
    return {
        "accepted": True,
        "canonical_path": canonical_path,
        "event": payload.event,
        "matched": matched,
    }


# ─── Per-row actions ─────────────────────────────────────────────────────


class RequeueRequest(BaseModel):
    # Canonical path under media_root. We don't requeue by scan_id because
    # a scan can have multiple paths; the user picks one row at a time.
    path: str
    reverse: bool = False


# #58: subgen-side cancel. Proxies to subarr-subgen v4.4 POST /queue/cancel.
class CancelRequest(BaseModel):
    path: str
    # #674 / #679: which worker to cancel on. None = primary.
    worker_id: str | None = None


@router.post("/queue/cancel")
async def cancel_queued(req: CancelRequest, request: Request) -> dict:
    """Cancel a queued (NOT processing) task in subgen. Routes through
    the v4.4 capability — if the live subgen doesn't advertise
    queue_cancel, return 503 so the UI can show 'upgrade subgen to v4.4'.

    Response body mirrors what subgen returns:
      { cancelled: bool, reason?: str, path: str }
    """
    # The path here is a SUBGEN queue key — it lives in subgen's path space
    # (e.g. /media/...), which is NOT the same mount as subarr's media root
    # (/media/library/...). It comes straight from GET /api/queue, and
    # subgen matches its queue by EXACT path. So pass it through verbatim:
    # stripping the leading slash or canonicalising it against subarr's root
    # (the previous behaviour) made every cancel miss with "not in queue".
    # subgen only does an in-memory queue lookup here, so this never touches
    # the filesystem; a basic traversal guard is the only check that applies.
    canonical = (req.path or "").strip()
    if not canonical:
        raise HTTPException(400, detail="path required")
    if ".." in canonical:
        raise HTTPException(400, detail=f"invalid path: {canonical!r}")
    subgen = request.app.state.subgen
    if subgen_pool.is_multi_pool(subgen):
        # #674 / #679: the target worker's own caps gate the cancel, and the
        # cancel goes to that worker only (None = primary).
        target = req.worker_id or subgen_workers.PRIMARY_ID
        try:
            subgen.worker(target)
        except KeyError:
            raise HTTPException(404, detail="unknown worker")
        caps = subgen.caps(target)
        if caps is None or not getattr(caps, "queue_cancel", False):
            raise HTTPException(
                503,
                detail=(
                    "queue_cancel capability missing — upgrade subarr-subgen to v4.4+. "
                    "Current subgen rev: " + (getattr(caps, "subarr_subgen_patch_rev", None) or "vanilla")
                ),
            )
        try:
            result = await subgen.queue_cancel(canonical, worker_id=target)
        except SubgenUnavailable as e:
            raise HTTPException(502, detail=f"subgen unavailable: {e}")
        return result
    if req.worker_id not in (None, subgen_workers.PRIMARY_ID):
        raise HTTPException(404, detail="unknown worker")
    caps = getattr(request.app.state, "subgen_caps", None)
    if caps is None or not getattr(caps, "queue_cancel", False):
        raise HTTPException(
            503,
            detail=(
                "queue_cancel capability missing — upgrade subarr-subgen to v4.4+. "
                "Current subgen rev: " + (getattr(caps, "subarr_subgen_patch_rev", None) or "vanilla")
            ),
        )
    try:
        result = await subgen.queue_cancel(canonical)
    except SubgenUnavailable as e:
        raise HTTPException(502, detail=f"subgen unavailable: {e}")
    return result


@router.post("/queue/requeue", status_code=202)
async def requeue(req: RequeueRequest, request: Request) -> dict:
    """Resubmit a single path through the pending queue (#169). Routes via the
    same advanced queue as everything else (manual priority → fed first), rather
    than submitting immediately. The feeder creates the scan_store history row +
    records provenance at submit time, so the new attempt still appears in
    history with its own outcome and the original row is untouched."""
    canonical = (req.path or "").strip().strip("/")
    if not canonical:
        raise HTTPException(400, detail="path required")
    try:
        target = canonical_to_fs(canonical)
    except PathOutsideRootError:
        raise HTTPException(400, detail=f"path escapes media root: {canonical!r}")
    if not target.exists():
        raise HTTPException(404, detail=f"not found on disk: {canonical!r}")
    # #229: pass the audio_language_override if the user has verified
    # this file's audio language. Previously requeue lacked this lookup
    # so subgen would silently skip any file whose audio tag matched
    # SKIP_IF_AUDIO_LANGUAGES — the requeue click "succeeded" (200 OK,
    # green chip) but no transcription ever happened. The user had no
    # working manual recovery path. Shared helper with coverage_queue.
    audio_language_override = resolve_audio_language_override(
        getattr(request.app.state, "audio_lang", None),
        canonical,
        caller="requeue",
        log=log,
        # [#498] Let the resolver see whether this subgen would skip the
        # language it is about to declare. None on builds that do not
        # advertise it, which the resolver treats as 'cannot tell'.
        skip_audio_languages=getattr(
            getattr(request.app.state, "subgen_caps", None), "skip_audio_languages", None
        ),
    )
    # #169: route through the pending queue like manual submit. enqueue carries
    # the #229 audio_language_override on the row; the feeder applies it at
    # submit time and records provenance. Manual priority + kick() = near-
    # immediate. enqueue dedups if the path is already pending/in-flight.
    # #629: carry the Sonarr/Radarr ids like the scheduler does, or completion
    # cannot tell Bazarr about the new subtitle.
    from ..coverage_cache import enqueue_ids_for

    ids = enqueue_ids_for(request.app.state, [canonical]).get(canonical, {})
    pending = request.app.state.pending_queue
    job = pending.enqueue(canonical, source="manual", audio_language_override=audio_language_override, **ids)
    request.app.state.queue_feeder.kick()
    _invalidate_history_cache(request.app.state)
    return {"job": job.id, "path": canonical, "status": "pending"}


@router.delete("/queue/scan/{scan_id}")
async def delete_scan(scan_id: str, request: Request) -> dict:
    """Drop one scan from history. Doesn't touch the live subgen queue —
    that's controlled by subgen itself (subarr-subgen v4.3 task #58 wires
    pause/cancel for live jobs). This is purely scan_store cleanup."""
    store = request.app.state.scans
    if not store.delete(scan_id):
        raise HTTPException(404, detail=f"scan {scan_id} not found")
    _invalidate_history_cache(request.app.state)
    return {"deleted": True, "scan_id": scan_id}


class ClearRequest(BaseModel):
    # Which categories to purge from history. Maps to scan_store SCAN_STATUS_*.
    # Valid: "done" | "error". "skipped" alone isn't a scan-level status
    # (skipped is per-path); a scan with only skipped paths ends up
    # SCAN_STATUS_DONE with all results skipped, so "done" handles that.
    statuses: list[str]
    older_than_s: int | None = None


@router.post("/queue/clear")
async def clear_history(req: ClearRequest, request: Request) -> dict:
    """Bulk-purge scan history. Default categories the UI offers: done +
    error. Optional `older_than_s` lets the user say e.g. 'clear everything
    older than 1 day' (default: no age cutoff — purges all matching)."""
    valid = {SCAN_STATUS_DONE, SCAN_STATUS_ERROR}
    bad = [s for s in req.statuses if s not in valid]
    if bad:
        raise HTTPException(400, detail=f"invalid statuses: {bad}; allowed: {sorted(valid)}")
    store = request.app.state.scans
    cutoff = (time.time() - req.older_than_s) if req.older_than_s else None
    n = store.delete_where_status_in(req.statuses, older_than=cutoff)
    return {"deleted": n, "statuses": req.statuses, "older_than_s": req.older_than_s}


# ─── #66/#116: pending-queue authority (mutation + control) ──────────
#
# The pending queue is subarr's own backlog in front of subgen (pending_queue
# store + feeder). Pending rows are fully ours → reorder/promote/demote/remove.
# Once a row is 'submitted' it lives in subgen's queue → mutation is rejected
# (409); cancel it via /queue/cancel like any subgen item. pause/target_depth
# live on the auto-queue rules so the feeder reads them live (no restart).
from ..pending_queue import STATUS_PENDING  # noqa: E402


class PendingMoveRequest(BaseModel):
    before_id: str | None = None
    after_id: str | None = None


class PendingStepRequest(BaseModel):
    dir: str  # "up" | "down"


class QueueControlRequest(BaseModel):
    paused: bool | None = None
    target_depth: int | None = None


@router.get("/queue/pending")
async def list_pending(request: Request) -> dict:
    """The pending backlog (reorderable) + what subarr currently has submitted
    to subgen, plus the live feed controls."""
    store = request.app.state.pending_queue
    rules = request.app.state.schedule.get_rules()
    pending = [j.to_dict() for j in store.list(status=STATUS_PENDING)]
    subgen = getattr(request.app.state, "subgen", None)
    if subgen_pool.is_multi_pool(subgen):
        # #674 / #679: D2 — a pending row with a stored worker_id is HELD for
        # that worker. `held_for` is the worker's name (the id when unknown);
        # None = unassigned. Only in multi; single rows stay exactly as today.
        for job in pending:
            wid = job.get("worker_id")
            if wid is None:
                job["held_for"] = None
                continue
            try:
                job["held_for"] = subgen.worker(wid).name
            except KeyError:
                job["held_for"] = wid
    return {
        "pending": pending,
        "submitted": [j.to_dict() for j in store.list(status="submitted")],
        "counts": store.count_by_status(),
        "paused": rules.queue_paused,
        "target_depth": rules.queue_target_depth,
    }


@router.post("/queue/control")
async def set_queue_control(req: QueueControlRequest, request: Request) -> dict:
    """Toggle the feed (pause/resume) and/or set the target depth. Persisted on
    the auto-queue rules; the feeder picks it up on its next tick."""
    schedule = request.app.state.schedule
    rules = schedule.get_rules()
    if req.paused is not None:
        rules.queue_paused = bool(req.paused)
    if req.target_depth is not None:
        rules.queue_target_depth = max(0, int(req.target_depth))
    schedule.set_rules(rules)
    return {"paused": rules.queue_paused, "target_depth": rules.queue_target_depth}


def _require_pending(store, job_id: str):
    """Fetch a job and ensure it's still pending (not yet handed to subgen).
    Submitted rows can't be reordered — they're subgen's now (409)."""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, detail=f"pending job {job_id!r} not found")
    if job.status != STATUS_PENDING:
        raise HTTPException(
            409,
            detail=(
                f"job {job_id!r} is {job.status} — already handed to subgen; "
                "reorder only applies to pending jobs (cancel it instead)."
            ),
        )
    return job


@router.post("/queue/pending/{job_id}/move")
async def move_pending(job_id: str, req: PendingMoveRequest, request: Request) -> dict:
    store = request.app.state.pending_queue
    _require_pending(store, job_id)
    if not (req.before_id or req.after_id):
        raise HTTPException(400, detail="provide before_id or after_id")
    try:
        return store.move(job_id, before_id=req.before_id, after_id=req.after_id).to_dict()
    except KeyError as e:
        raise HTTPException(404, detail=str(e))


@router.post("/queue/pending/{job_id}/move-step")
async def move_step_pending(job_id: str, req: PendingStepRequest, request: Request) -> dict:
    """Move a job one step up/down. The neighbour is resolved server-side from
    current state, so the reorder can't target a stale row (the feeder churns the
    pending list + the UI polls on an interval) — fixes #336 (arrows that no-op or
    stop working after a few clicks)."""
    if req.dir not in ("up", "down"):
        raise HTTPException(400, detail="dir must be 'up' or 'down'")
    store = request.app.state.pending_queue
    _require_pending(store, job_id)
    try:
        return store.move_step(job_id, up=(req.dir == "up")).to_dict()
    except KeyError as e:
        raise HTTPException(404, detail=str(e))


@router.post("/queue/pending/{job_id}/promote")
async def promote_pending(job_id: str, request: Request) -> dict:
    store = request.app.state.pending_queue
    _require_pending(store, job_id)
    return store.promote(job_id).to_dict()


@router.post("/queue/pending/{job_id}/demote")
async def demote_pending(job_id: str, request: Request) -> dict:
    store = request.app.state.pending_queue
    _require_pending(store, job_id)
    return store.demote(job_id).to_dict()


@router.delete("/queue/pending/{job_id}")
async def remove_pending(job_id: str, request: Request) -> dict:
    store = request.app.state.pending_queue
    if not store.remove(job_id):
        raise HTTPException(404, detail=f"pending job {job_id!r} not found")
    return {"deleted": True, "id": job_id}


@router.post("/queue/pending/{job_id}/hand-off")
async def hand_off_pending(job_id: str, request: Request) -> dict:
    """#674 / #679: release a job held for a worker back to the unassigned pool.
    The user chose it, so handoff_count is left unchanged (D4)."""
    store = request.app.state.pending_queue
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, detail=f"pending job {job_id!r} not found")
    if job.status != STATUS_PENDING or job.worker_id is None:
        raise HTTPException(409, detail="job is not held for a worker")
    store.release_hold(job_id)
    return store.get(job_id).to_dict()


@router.post("/queue/backfill")
async def backfill_library(request: Request) -> dict:
    """#116: load the whole verified-gap backlog into the pending queue as
    low-priority backfill. The feeder then drains it gently at target_depth, so
    a 500-gap library closes in the background instead of stampeding the GPU.
    Honours the same auto-queue quality filters; dedups against what's already
    pending/in-flight (so re-running just tops up). Reads the cached coverage
    snapshot — run a coverage walk first if it's cold."""
    from ..backfill import eligible_backfill_items
    from ..coverage_engine import CoverageItem

    cov = getattr(request.app.state, "coverage_cache", None)
    snap = cov.get_cached() if cov is not None else None
    if snap is None:
        raise HTTPException(409, detail="coverage cache not warm yet — run a coverage walk first")

    items = [CoverageItem.from_dict(d) for d in snap.items]
    rules = request.app.state.schedule.get_rules()
    pending = request.app.state.pending_queue
    prov = request.app.state.provenance
    in_flight = {e.canonical_path for e in prov.pending()} | pending.active_paths()

    # #545: never backfill a file whose most recent attempt produced no subtitle.
    from ..provenance import NO_OUTPUT_COOLDOWN_S

    suppressed = prov.no_output_paths_since(time.time() - NO_OUTPUT_COOLDOWN_S)
    eligible = eligible_backfill_items(items, rules, in_flight_paths=in_flight, suppressed_paths=suppressed)
    enqueued = 0
    for it in eligible:
        canonical = it.file_canonical_path or it.canonical_path
        if not canonical:
            continue
        pending.enqueue(
            canonical,
            source="backfill",
            series_id=it.bazarr_sonarr_id,
            sonarr_episode_id=it.bazarr_episode_id,
            radarr_movie_id=it.bazarr_radarr_id,
        )
        enqueued += 1

    counts = pending.count_by_status()
    return {
        "enqueued": enqueued,
        "pending_total": counts.get(STATUS_PENDING, 0),
        "snapshot_age_s": round(time.time() - snap.generated_at, 1),
    }
