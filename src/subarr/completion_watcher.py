"""Background watcher: subgen completion → ledger update + Bazarr write-back.

Polls subgen's /queue every WATCHER_INTERVAL_S seconds. For each pending
ledger entry, asks: is the canonical_path still in subgen's queued or
processing lists? If yes → still in flight, leave alone. If no → consider
the transcribe completed; mark completed_at, then (if the entry has a
series_id) trigger Bazarr's scan-disk-series task so Bazarr picks up the
new .srt without waiting for its periodic scan.

Approach: poll-vs-watch tradeoff.
- POLL is simpler, restart-safe (state lives in the SQLite ledger), and
  precise enough at 30s granularity for transcribes that take 5-15
  minutes per episode.
- WATCH (docker logs subgen --follow + parse 'WORKER FINISH' lines) would
  be lower-latency and more precise per-file, but the streaming
  generator is fragile across container restarts and overkill for this
  cadence. Keep poll for v1.1; revisit if user wants snappier feedback.

If subarr restarts mid-watch, pending rows simply get re-polled on next
boot — no state loss. If subgen restarts, the watcher will observe the
path no longer in the queue and falsely mark it completed (best-effort
behaviour; the worst case is a redundant Bazarr scan-disk-series, which
is harmless).
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path, PurePosixPath

from .aftercare import evaluate_subtitle
from .arr_id_lookup import ArrIdResolver
from .integrations import IntegrationError
from .paths import PathOutsideRootError, canonical_to_fs, library_for_canonical, srt_sidecar_names
from .integrations.bazarr import BazarrClient
from .integrations.plex import PlexClient
from .provenance import NO_OUTPUT_COOLDOWN_S, OUTCOME_NO_OUTPUT, OUTCOME_WRITTEN, ProvenanceStore
from .subgen_client import SubgenClient, SubgenUnavailable
from .subtitle_retime import retime_srt

log = logging.getLogger(__name__)

# #545: a job whose path has left subgen's queue but has no subtitle sidecar is
# only judged NO OUTPUT once it is at least this old. Between the ledger row being
# written and subgen accepting /batch, the path is in neither queue; judging it
# then would hold back a file that is about to transcribe normally.
NO_OUTPUT_MIN_AGE_S = 120
# #613: tolerance when comparing a sidecar's mtime with a job's queued_at. The
# file's mtime comes from the share's clock, queued_at from subarr's.
SIDECAR_MTIME_SLACK_S = 300


def _fresh_names(parent: Path, names: list[str], since: float) -> set[str]:
    """The sidecars in `names` modified at or after `since` (less the slack)."""
    cutoff = float(since) - SIDECAR_MTIME_SLACK_S
    fresh: set[str] = set()
    for n in names:
        try:
            if (parent / n).stat().st_mtime >= cutoff:
                fresh.add(n)
        except OSError:
            continue
    return fresh


def _upload_language(srt_name: str, video_stem: str) -> str:
    """ISO-639-1 language to label a direct Bazarr upload with (#613).

    Read from the name of the file being uploaded, because that name is what
    subgen wrote: `<stem>.nor.srt` is Norwegian whatever the job was expected
    to produce. This used to be a hardcoded "en", so every transcription that
    was not English reached Bazarr labelled English.

    Only the part AFTER the video's own stem is read, and only a code Whisper
    can produce counts, so a title word (`Doctor.Who.srt`) is never sent as a
    language. `hi` is a hearing-impaired marker when a language precedes it
    (`.en.hi.srt`) and Hindi otherwise. A name with no language in it keeps
    "en", subgen's default output language and what every earlier release sent.
    """
    from .langs import WHISPER_LANGUAGES, normalize_lang

    name = srt_name.replace("\\", "/").rsplit("/", 1)[-1]
    tail = name[len(video_stem) :] if name.startswith(video_stem) else name
    if tail.lower().endswith(".srt"):
        tail = tail[:-4]
    codes = [normalize_lang(t) for t in tail.split(".") if t]
    langs = [c for c in codes if c in WHISPER_LANGUAGES]
    if not langs:
        return "en"
    if langs[-1] == "hi" and len(langs) > 1:
        return langs[-2]
    return langs[-1]


def choose_srt_sidecar(stem: str, names: list[str], fresh: set[str] | None = None) -> str | None:
    """Pick which sibling .srt is the one subgen just wrote, from `names`.

    [#499] This used to be "prefer <stem>.en.srt, else the first glob hit".
    Both halves were wrong in practice:

    - Subgen can embed its own name and the model into the filename
      (SHOW_IN_SUBNAME_SUBGEN / SHOW_IN_SUBNAME_MODEL), producing
      `<stem>.subgen.large-v3.eng.srt`. That is not `<stem>.en.srt`, so the
      real output fell through to the fallback.
    - The fallback was glob order, i.e. filesystem order. With any other
      sibling present, which file got scored was effectively arbitrary. The
      reporter measured aftercare grading a stale 763-cue file while subgen's
      actual 1,317-cue output sat beside it.

    Ranking, best first:
      0. the exact `<stem>.en.srt` (unchanged; what most installs produce)
      1. carries subgen's marker AND an English tag (`.en.` or `.eng.`)
      2. carries subgen's marker, language unknown
      3. any other sibling
      4. a `.forced.` sidecar, which subarr writes itself (#364) and which is a
         handful of foreign-dialogue cues, never a full transcript

    Ties break on the sorted name so the answer never depends on the order the
    filesystem happened to return.

    [#613] `fresh` names the siblings written since the job was queued. When
    any exist, only they are ranked: subgen's output is always written after
    the job is queued, so an older sidecar (an English subtitle Bazarr had
    already downloaded, beside a Norwegian job) can never displace it. With no
    fresh sibling, or no `fresh` given, every sibling is ranked as before.
    """
    prefix = f"{stem}."
    siblings = [n for n in names if n.startswith(prefix) and n.lower().endswith(".srt")]
    if not siblings:
        return None
    if fresh:
        recent = [n for n in siblings if n in fresh]
        if recent:
            siblings = recent

    exact = f"{stem}.en.srt"
    if exact in siblings:
        return exact

    def rank(name: str) -> tuple[int, str]:
        tail = name[len(stem) :].lower()
        if ".forced." in tail:
            return (4, name)
        subgen = ".subgen." in tail or tail.startswith(".subgen.")
        english = ".en." in tail or ".eng." in tail
        if subgen and english:
            return (1, name)
        if subgen:
            return (2, name)
        return (3, name)

    return min(siblings, key=rank)


WATCHER_INTERVAL_S = 30
# Bazarr task IDs vary across versions. Discovered at runtime by matching
# both job_id AND name fields. Hint order = priority: first match wins.
#
# Verified against live Bazarr 1.5.6 (2026-05-28):
#   series_full_scan_subtitles → "Index All Existing Episodes Subtitles"
#     ↑ THE RIGHT TASK — disk scan, picks up new .srt files we just wrote
#   update_series → "Sync with Sonarr" (metadata only, NOT disk scan — wrong)
#   wanted_search_missing_subtitles_series → searches providers, not disk
#
# Earlier subarr versions used a hint list that prioritised the wrong tasks
# (update_series / sync_episodes); the watcher silently never triggered
# Bazarr because the actual scan-disk task name is `series_full_scan_subtitles`.
_BAZARR_SCAN_TASK_HINTS = (
    "series_full_scan_subtitles",  # Bazarr 1.5.x — episodes
    "movies_full_scan_subtitles",  # Bazarr 1.5.x — movies (we mostly do episodes)
    "scan_disk_series",  # forward-compat
    "scan_disk_episodes",
    "scan disk",  # human-readable fallback
    "index all existing episodes",  # human-readable name match
)


class CompletionWatcher:
    def __init__(
        self,
        subgen: SubgenClient | None = None,
        bazarr: BazarrClient | None = None,
        provenance: ProvenanceStore = None,
        interval_s: int = WATCHER_INTERVAL_S,
        caps_provider=None,
        plex: PlexClient | None = None,
        bundle_provider=None,
        subgen_provider=None,
        aftercare_store=None,
        duration_lookup=None,
        generations=None,
        worker_caps_provider=None,
    ):
        # Clients are resolved live so onboarding can swap them on
        # app.state without restarting the watcher. When a bundle_provider
        # is given, bazarr + plex come from the live bundle; otherwise the
        # directly-passed clients are used (backward compatible).
        self._bundle_provider = bundle_provider
        self._bazarr_direct = bazarr
        self._plex_direct = plex
        self._subgen_provider = subgen_provider or (lambda: subgen)
        self._provenance = provenance
        self._interval_s = interval_s
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # #364: strong refs to in-flight at-import forced-segment scans. CPython
        # keeps only a WEAK ref to a bare create_task, so a long scan (VAD ->
        # per-utterance LID -> translate) can be GC-cancelled mid-flight and the
        # .forced.en.srt silently never lands. Hold each task here; the
        # done-callback discards it (see _maybe_forced_segment).
        self._forced_segment_tasks: set = set()
        # #161 P3: scan-disk task id cached PER Bazarr instance (key = base_url).
        self._bazarr_task_ids: dict[str, str] = {}
        # Cached caps. When /queue is missing (vanilla subgen), the
        # _pass_pending queue-poll is skipped + a one-time warning logs.
        # v1.x will add a file-watch fallback that detects .srt sidecars
        # landing on disk so provenance entries can still auto-complete.
        self._caps_provider = caps_provider or (lambda: None)
        self._warned_no_queue = False
        self._aftercare = aftercare_store
        # #216: canonical_path -> media duration_s (or None), resolved from
        # the ffprobe cache. Enables aftercare's sync-overrun signal.
        self._duration_lookup = duration_lookup or (lambda canonical: None)
        # #629: ids for a job queued without them, resolved from the arrs.
        self._arr_ids = ArrIdResolver()
        # #674 / #679: the generation store + per-worker caps lookup for a
        # multi-worker pool. Both are optional; without them the watcher falls
        # back to today's single-queue behaviour.
        self._generations = generations
        self._worker_caps_provider = worker_caps_provider
        # #674 / #679: the last queue dict read per worker in a MULTI pass
        # (worker id -> queue), used to spot duplicates still queued elsewhere.
        self._last_queues: dict[str, dict] = {}
        # #674 / #679: worker ids whose missing-/queue warning was already
        # logged, so a compat worker does not spam the log every tick.
        self._warned_no_queue_workers: set[str] = set()

    @property
    def _subgen(self):
        return self._subgen_provider()

    @property
    def _bazarr(self):
        return self._bundle_provider().bazarr if self._bundle_provider else self._bazarr_direct

    @property
    def _plex(self):
        return self._bundle_provider().plex if self._bundle_provider else self._plex_direct

    @property
    def _media_servers(self):
        if self._bundle_provider:
            return self._bundle_provider().media_servers
        return [self._plex_direct] if self._plex_direct else []

    def _bazarr_for(self, canonical_path: str):
        """#161 P3: the Bazarr client for the instance that owns this row's
        library (instance 0 when single-stack / unbound). Falls back to the
        directly-injected client when there is no bundle provider."""
        if self._bundle_provider is None:
            return self._bazarr_direct
        bundle = self._bundle_provider()
        return bundle.client_for("bazarr", library_for_canonical(canonical_path).bazarr_id)

    async def _bazarr_task_for(self, bz) -> str | None:
        """Discover + cache the Bazarr scan-disk task id for THIS instance
        (keyed by base_url; cached on success only, so a transient failure can
        retry next tick)."""
        key = getattr(bz, "_base_url", "") or str(id(bz))
        cached = self._bazarr_task_ids.get(key)
        if cached:
            return cached
        try:
            tasks = await bz.list_tasks()
        except IntegrationError as e:
            log.warning("bazarr list_tasks failed: %s", e)
            return None
        for hint in _BAZARR_SCAN_TASK_HINTS:
            h = hint.lower()
            for t in tasks:
                job_id = (t.get("job_id") or "").lower()
                name = (t.get("name") or "").lower()
                if h in job_id or h in name:
                    tid = t.get("job_id") or t.get("id") or t.get("name")
                    self._bazarr_task_ids[key] = tid
                    log.info("bazarr scan-disk task for %s: %s (hint %r)", key, tid, hint)
                    return tid
        log.warning(
            "no bazarr scan-disk task matched hints for %s; job_ids: %s",
            key,
            [t.get("job_id") for t in tasks][:20],
        )
        return None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="subarr-completion-watcher")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        # #364: best-effort cancel any in-flight at-import forced-segment scans
        # so a shutdown never leaves them dangling. Don't await (stop() does not
        # await other tasks); the done-callback empties the set as they unwind.
        for t in list(self._forced_segment_tasks):
            t.cancel()

    async def run_once(self) -> None:
        """#252 run-now: perform exactly one watcher tick.

        A public alias for the cycle the loop already runs, so app.py can
        register a trigger without reaching into a private and so the button
        provably does the same work as the schedule.
        """
        await self._tick()

    async def _loop(self) -> None:
        log.info("completion watcher started (interval=%ds)", self._interval_s)
        while not self._stop.is_set():
            try:
                await self._tick()
                _h = getattr(self, "_health", None)  # #157 supervision hook
                if _h:
                    _h.record_success("completion-watcher", expected_interval_s=self._interval_s)
            except Exception as e:
                _h = getattr(self, "_health", None)
                if _h:
                    _h.record_failure("completion-watcher", e, expected_interval_s=self._interval_s)
                log.exception("completion watcher tick failed: %s", e)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval_s)
                # If stop was set we exit; otherwise the timeout fires and we loop.
            except asyncio.TimeoutError:
                pass
        log.info("completion watcher stopped")

    async def _tick(self) -> None:
        # Two passes per tick:
        #   1. Pending entries → check subgen queue, mark complete + trigger Bazarr
        #   2. Completed-but-not-notified entries → retry Bazarr trigger.
        #      Covers the case where a prior subarr version had the wrong
        #      task hints (or Bazarr was down) and the trigger silently
        #      no-op'd. Self-healing.
        await self._pass_pending()
        await self._pass_heal_no_output()
        await self._pass_retry_bazarr_notify()

    async def _pass_heal_no_output(self) -> None:
        """#558: undo a NO OUTPUT verdict that was wrong.

        Until 2.7.9 the sidecar lookup could not see a subtitle next to a video
        with [brackets] in its name, so real output was recorded as none: listed
        under Queue Issues, held back for the cooldown, and every write-back step
        skipped. A row inside the hold window whose subtitle is found now is
        re-marked WRITTEN and runs the write-back it missed. A genuine no-output
        row has no sidecar and is left alone, and a re-marked row is never
        selected again, so this settles in one pass."""
        try:
            rows = self._provenance.no_output_entries_since(time.time() - NO_OUTPUT_COOLDOWN_S)
        except AttributeError:
            return  # older provenance store
        for entry in rows:
            if not self._find_srt_sidecar(entry.canonical_path, getattr(entry, "queued_at", None)):
                continue
            self._provenance.set_outcome(entry.id, OUTCOME_WRITTEN)
            log.warning(
                "completion: %s was recorded as no subtitle, but its subtitle is on disk (#558); "
                "re-marked written and running the write-back it skipped (ledger #%d)",
                entry.canonical_path,
                entry.id,
            )
            await self.complete_entry(entry, outcome=OUTCOME_WRITTEN)

    async def _pass_pending(self) -> None:
        pending = self._provenance.pending()
        if not pending:
            return
        subgen = self._subgen
        from . import pending_feeder, subgen_pool

        # #674 / #679: a pool-aware, multi-worker subgen polls every worker's
        # queue once per pass. The single-worker / non-pool path below stays
        # byte-identical to today's code (D3).
        if pending_feeder._is_pool_aware(subgen) and subgen_pool.is_multi_pool(subgen):
            await self._pass_pending_multi(subgen, pending)
            return
        # Compat-mode check: if subgen lacks /queue, this pass can't work.
        # Log once + bail; v1.x adds the file-watch fallback.
        caps = self._caps_provider()
        if caps is not None and caps.reachable and not caps.has_queue:
            if not self._warned_no_queue:
                # A missing /queue means the running CODE is vanilla, which is
                # NOT the same as "the image is vanilla" -- and saying the
                # latter sends the operator looking in the wrong place. See
                # coaxk/subarr-subgen#59, where subarr-subgen was pulled
                # correctly and UPDATE=True made its launcher download vanilla
                # subgen.py over our patched one at every start.
                log.warning(
                    "completion watcher: subgen has no /queue endpoint "
                    "(compat mode). %d pending provenance entries won't "
                    "auto-complete via queue polling. Either subgen is the "
                    "vanilla upstream image, or it IS subarr-subgen but is "
                    "running vanilla code because UPDATE / LAUNCHER_UPDATE / "
                    "BRANCH made its launcher re-download subgen.py over the "
                    "patched one (subarr-subgen#59; fixed in image "
                    "2026.08.1-r7, and unsetting those vars fixes it on any "
                    "build). File-watch fallback is v1.x.",
                    len(pending),
                )
                self._warned_no_queue = True
            return
        try:
            q = await self._subgen.queue()
        except SubgenUnavailable as e:
            log.debug("subgen queue unreachable, skipping pending pass: %s", e)
            return

        in_flight: set[str] = set()
        for t in (q.get("queued") or []) + (q.get("processing") or []):
            if isinstance(t, dict) and t.get("path"):
                in_flight.add(t["path"])

        from .paths import canonical_to_subgen_batch

        for entry in pending:
            subgen_path = canonical_to_subgen_batch(entry.canonical_path)
            if subgen_path in in_flight:
                continue
            # #545: left the queue is not the same as wrote a subtitle.
            verdict = self._output_verdict(entry)
            if verdict == "wait":
                continue
            if verdict == OUTCOME_NO_OUTPUT:
                self._record_no_output(entry)
                continue
            await self.complete_entry(entry, outcome=verdict)

    def _warn_worker_no_queue(self, worker_id: str, pending_count: int) -> None:
        """#674 / #679: once per worker, say that its /queue is missing.

        Same meaning as the single-worker compat-mode warning: a worker with
        no /queue cannot be polled, and the common cause is vanilla code
        running in the image (not necessarily a vanilla image)."""
        if worker_id in self._warned_no_queue_workers:
            return
        log.warning(
            "completion watcher: subgen worker %s has no /queue endpoint "
            "(compat mode). %d pending provenance entries won't auto-complete "
            "via queue polling. Either the worker runs the vanilla upstream "
            "image, or it IS subarr-subgen but is running vanilla code because "
            "UPDATE / LAUNCHER_UPDATE / BRANCH made its launcher re-download "
            "subgen.py over the patched one. File-watch fallback is v1.x.",
            worker_id,
            pending_count,
        )
        self._warned_no_queue_workers.add(worker_id)

    async def _pass_pending_multi(self, subgen, pending) -> None:
        """#674 / #679: pending pass over a multi-worker pool.

        Each entry is judged against the queue of the worker that owns it
        (worker_id NULL = primary). A worker whose queue could not be read is
        skipped for the whole pass (nothing completed, no verdict). A worker
        that is disabled or no longer in the pool can no longer be polled: its
        entry closes as WRITTEN only when a sidecar is on disk, never as
        no_output. An arbitrated entry belongs to the arbiter and is never
        recorded as no_output here.
        """
        from . import paths, subgen_handoff, subgen_workers

        try:
            results = await subgen.queue_all(skip_unreachable=True)
        except Exception as e:  # noqa: BLE001 — subgen down → nothing completed
            log.debug("subgen queue_all unreachable, skipping pending pass: %s", e)
            return

        readable: dict[str, dict] = {}
        for r in results:
            if r.error is None and isinstance(r.queue, dict):
                readable[r.worker_id] = r.queue
        self._last_queues = readable

        listed: dict[str, set[str]] = {}
        for worker_id, q in readable.items():
            in_queue: set[str] = set()
            for t in (q.get("queued") or []) + (q.get("processing") or []):
                if isinstance(t, dict) and t.get("path"):
                    in_queue.add(t["path"])
            listed[worker_id] = in_queue

        enabled_ids = {w.id for w in subgen.enabled()}
        worker_by_id = {w.id: w for w in subgen.workers}

        for entry in pending:
            try:
                owner = subgen_workers.owner_worker_id(entry.worker_id)
                if owner in readable:
                    caps = (
                        self._worker_caps_provider(owner)
                        if self._worker_caps_provider is not None
                        else subgen.caps(owner)
                    )
                    if caps is not None and caps.reachable and not caps.has_queue:
                        self._warn_worker_no_queue(owner, len(pending))
                        continue
                    try:
                        mapped = paths.canonical_to_subgen_batch(entry.canonical_path, worker_by_id[owner])
                    except ValueError:
                        # Unmappable on this worker (unmounted library / bad
                        # canonical) means it is not listed in this queue.
                        mapped = None
                    if mapped is not None and mapped in listed.get(owner, set()):
                        continue
                    arbitrated = self._generations is not None and subgen_handoff.is_arbitrated(
                        subgen, owner, entry.submitted_generation, self._generations
                    )
                    if arbitrated:
                        if self._find_srt_sidecar(entry.canonical_path, entry.queued_at):
                            await self.complete_entry(entry, outcome=OUTCOME_WRITTEN)
                        continue
                    verdict = self._output_verdict(entry)
                    if verdict == "wait":
                        continue
                    if verdict == OUTCOME_NO_OUTPUT:
                        self._record_no_output(entry)
                        continue
                    await self.complete_entry(entry, outcome=verdict)
                elif owner in enabled_ids:
                    # Enabled but its queue was unreadable this pass: skip the
                    # entry unchanged; the next readable pass decides it.
                    continue
                else:
                    # Disabled or no longer in the pool: never record
                    # no_output. Only an actual sidecar closes the row.
                    if self._find_srt_sidecar(entry.canonical_path, entry.queued_at):
                        await self.complete_entry(entry, outcome=OUTCOME_WRITTEN)
                    continue
            except Exception as e:  # noqa: BLE001 — one entry must not stop the pass
                log.warning(
                    "completion watcher: pending entry #%s (%s) failed: %s",
                    getattr(entry, "id", "?"),
                    getattr(entry, "canonical_path", "?"),
                    e,
                )
                continue

    def queued_duplicates(self, canonical_path: str) -> list[tuple[str, str]]:
        """#674 / #679: workers whose last-read queue still lists this path in
        "queued" (never "processing"), in pool worker order.

        Used by the completion webhook to cancel the same file queued on
        another worker after one worker finished it. A worker with no last
        queue, an unmappable path, or a non-pool-aware subgen contributes
        nothing.
        """
        from . import paths, pending_feeder

        subgen = self._subgen
        if not pending_feeder._is_pool_aware(subgen):
            return []
        out: list[tuple[str, str]] = []
        for worker in subgen.workers:
            q = self._last_queues.get(worker.id)
            if not isinstance(q, dict):
                continue
            try:
                mapped = paths.canonical_to_subgen_batch(canonical_path, worker)
            except ValueError:
                continue
            for t in q.get("queued") or []:
                if isinstance(t, dict) and t.get("path") == mapped:
                    out.append((worker.id, mapped))
                    break
        return out

    def _output_verdict(self, entry) -> str | None:
        """#545: what a job that has left subgen's queue produced.

        Returns OUTCOME_WRITTEN when a subtitle sidecar exists, OUTCOME_NO_OUTPUT
        when none does and the job is old enough to judge, "wait" when it is
        too young, and None when the path is not a single file (a season-folder
        job, or a file since removed) so the existing completion runs unjudged.
        Existence only, never mtimes: NAS clock skew would make a real
        subtitle look stale and hold back a working file."""
        try:
            full = canonical_to_fs(entry.canonical_path)
            if not full.is_file():
                return None
        except (OSError, PathOutsideRootError):
            return None
        if self._find_srt_sidecar(entry.canonical_path, getattr(entry, "queued_at", None)):
            return OUTCOME_WRITTEN
        if time.time() - float(entry.queued_at) < NO_OUTPUT_MIN_AGE_S:
            return "wait"
        return OUTCOME_NO_OUTPUT

    def _record_no_output(self, entry) -> None:
        """#545: close the ledger row as NO OUTPUT. Nothing is written back:
        there is no subtitle to upload, retime, judge or refresh Plex for."""
        self._provenance.mark_completed(entry.id, outcome=OUTCOME_NO_OUTPUT)
        log.warning(
            "completion: %s left subgen's queue with no subtitle written (no speech in the audio, "
            "or subgen failed on it); recorded as no output, auto-queue holds it back for %d days "
            "(ledger #%d)",
            entry.canonical_path,
            NO_OUTPUT_COOLDOWN_S // 86400,
            entry.id,
        )

    async def complete_entry(self, entry, outcome: str | None = None) -> None:
        """Run the full completion flow for one ledger entry: mark it
        completed, write the .srt back to Bazarr (direct upload, falling
        back to a scan-disk trigger), and fire a Plex partial-scan.

        This is the single battle-tested completion path. It is invoked
        both by the polling pass (_pass_pending) and by the push-based
        webhook receiver (#87). Idempotent enough for either driver — a
        second call merely re-stamps completed_at and re-fires harmless
        best-effort write-backs.
        """
        self._provenance.mark_completed(entry.id, outcome=outcome)
        self._run_retime(entry)
        self._run_aftercare(entry)
        self._maybe_forced_segment(entry)  # #364: best-effort background deep-scan (never blocks)
        log.info("completion: %s (ledger #%d)", entry.canonical_path, entry.id)
        # v1.1-G: try direct multipart upload first (closes the loop
        # tightly + no race vs. Bazarr's filesystem scan). Falls back
        # to scan-disk task if upload fails or we lack episode_id.
        uploaded = await self._try_upload_to_bazarr(entry)
        if not uploaded and entry.series_id is not None:
            await self._trigger_bazarr_scan(entry.id, entry.series_id, entry.canonical_path)
        # v1.1.1: fire Plex partial-scan against the file's directory
        # so the freshly-written sidecar appears in Plex (and on Apple
        # TV) without waiting for Plex's periodic scan. Best-effort —
        # failure here doesn't unwind anything; Plex will pick it up
        # on the next periodic scan anyway.
        await self._maybe_plex_partial_scan(entry.canonical_path)

    async def complete_by_canonical(self, canonical_path: str, *, require_sidecar: bool = False) -> int:
        """Push entrypoint (#87): given a canonical path that subgen just
        reported finished via WEBHOOK_URL_COMPLETED, run the completion
        flow for every matching still-pending ledger entry.

        Returns the number of entries completed. Zero is normal and benign
        — it just means the polling pass already handled this path, or the
        path was never tracked by subarr (e.g. a subgen Plex/Tautulli
        auto-transcribe rather than a subarr-submitted job).

        #674 / #679: with require_sidecar=True (multi-worker webhook), an entry
        is completed only when a subtitle sidecar is on disk; otherwise it is
        left open (a webhook can race the subtitle landing)."""
        matches = [e for e in self._provenance.query_by_path(canonical_path) if e.completed_at is None]
        if not require_sidecar:
            for entry in matches:
                await self.complete_entry(entry)
            return len(matches)
        completed = 0
        for entry in matches:
            if not self._find_srt_sidecar(entry.canonical_path, entry.queued_at):
                log.info(
                    "completion: webhook for %s left ledger #%d open: no subtitle on disk yet",
                    entry.canonical_path,
                    entry.id,
                )
                continue
            await self.complete_entry(entry, outcome=OUTCOME_WRITTEN)
            completed += 1
        return completed

    async def _pass_retry_bazarr_notify(self) -> None:
        """Find ledger entries that completed but never successfully fired
        Bazarr's scan-disk task — e.g. because the task hint list was wrong
        in a previous subarr version, or Bazarr was down at the time. Retry
        the trigger so Bazarr eventually learns about the .srt and stops
        listing the episode as wanted.

        Bounded retry: only entries completed within the last 24h to avoid
        retrying ancient rows after a long downtime. Single Bazarr task
        trigger per tick is enough — the task scans the whole library."""
        try:
            stuck = self._provenance.completed_without_bazarr(max_age_s=86400)
        except AttributeError:
            return  # older provenance store without this method
        if not stuck:
            return
        # #161 P3: one library-wide trigger PER Bazarr instance. Bazarr's
        # series_full_scan_subtitles is library-wide, but with multiple stacks a
        # row's scan must fire on the Bazarr that owns its library — so group the
        # stuck rows by owning instance and fire each once.
        by_instance: dict[str, list] = {}
        clients: dict[str, object] = {}
        for entry in stuck:
            if entry.series_id is None:
                continue
            bz = self._bazarr_for(entry.canonical_path)
            key = getattr(bz, "_base_url", "") or str(id(bz))
            clients.setdefault(key, bz)
            by_instance.setdefault(key, []).append(entry)
        for key, entries in by_instance.items():
            # #372: isolate each instance. The task-discovery call (_bazarr_task_for)
            # only catches IntegrationError, so a non-IntegrationError from one
            # Bazarr's list_tasks would otherwise abort the pass for every remaining
            # instance. Mirror the scheduler's per-instance broad-except fan-out.
            try:
                bz = clients[key]
                if not bz.is_configured():
                    continue
                tid = await self._bazarr_task_for(bz)
                if tid is None:
                    continue
                await bz.trigger_task(tid)
                log.info(
                    "bazarr scan-disk retry fired on %s for %d completed-but-not-notified rows",
                    key,
                    len(entries),
                )
                # Mark each row notified so we don't keep re-firing.
                for entry in entries:
                    self._provenance.mark_bazarr_triggered(entry.id)
            except Exception as e:  # noqa: BLE001 - one instance's failure must not abort the rest
                log.warning("bazarr scan-disk retry failed on %s: %s", key, e)
                continue

    async def _fill_missing_arr_ids(self, entry) -> None:
        """#629: a job queued by hand can reach completion without Sonarr/Radarr
        ids (the enqueue-time snapshot only knows still-wanted files). Ask the
        arrs that own the row's library, set the ids on the entry for this
        write-back, and persist them so the scan-disk retry pass can use them."""
        if entry.series_id is not None or entry.sonarr_episode_id or entry.radarr_movie_id:
            return
        if self._bundle_provider is None:
            return
        bundle = self._bundle_provider()
        lib = library_for_canonical(entry.canonical_path)
        ids = await self._arr_ids.resolve(
            entry.canonical_path,
            bundle.client_for("sonarr", lib.sonarr_id),
            bundle.client_for("radarr", lib.radarr_id),
        )
        if not ids:
            return
        for k, v in ids.items():
            setattr(entry, k, v)
        try:
            self._provenance.set_arr_ids(entry.id, **ids)
        except Exception as e:  # noqa: BLE001 - the write-back below still uses the ids
            log.warning("could not persist resolved arr ids for ledger #%d: %s", entry.id, e)
        log.info("arr ids resolved for %s: %s (ledger #%d)", entry.canonical_path, ids, entry.id)

    async def _try_upload_to_bazarr(self, entry) -> bool:
        """v1.1-G: Multipart-upload the freshly-Whispered .srt directly
        to Bazarr. Returns True on success (skip scan-disk), False on any
        miss so the caller falls through to the legacy scan-disk trigger.

        Why both paths? Bazarr's upload endpoint was added in 1.4 and is
        the cleanest write-back — no race vs filesystem scans. But older
        Bazarrs or movie rows without a known radarr_id need the disk-scan
        fallback. Best-effort: any error → fallback path."""
        bz = self._bazarr_for(entry.canonical_path)
        if not bz.is_configured():
            return False
        srt_path = self._find_srt_sidecar(entry.canonical_path, getattr(entry, "queued_at", None))
        if srt_path is None:
            log.debug("upload: no .srt sidecar found for %s", entry.canonical_path)
            return False
        await self._fill_missing_arr_ids(entry)
        language = _upload_language(srt_path, PurePosixPath(entry.canonical_path).stem)
        try:
            if entry.sonarr_episode_id and entry.series_id:
                await bz.upload_episode_subtitle(
                    series_id=entry.series_id,
                    episode_id=entry.sonarr_episode_id,
                    language=language,
                    file_path=srt_path,
                )
                self._provenance.mark_bazarr_triggered(entry.id)
                log.info(
                    "bazarr upload OK for episode %d as %s (ledger #%d)",
                    entry.sonarr_episode_id,
                    language,
                    entry.id,
                )
                return True
            # #368: movie path — same direct upload, keyed by radarr_movie_id
            # (now carried on the job → provenance). Routes to the owning Bazarr
            # via _bazarr_for above. No radarr id → fall through to scan-disk.
            if entry.radarr_movie_id:
                await bz.upload_movie_subtitle(
                    radarr_id=entry.radarr_movie_id,
                    language=language,
                    file_path=srt_path,
                )
                self._provenance.mark_bazarr_triggered(entry.id)
                log.info(
                    "bazarr upload OK for movie %d as %s (ledger #%d)",
                    entry.radarr_movie_id,
                    language,
                    entry.id,
                )
                return True
            # #629: say so. With no ids the scan-disk fallback is skipped too
            # (it needs series_id), so Bazarr hears nothing about this subtitle.
            if entry.series_id is None:
                log.info(
                    "bazarr not notified for %s: no Sonarr/Radarr ids on the job and none found in the arrs (ledger #%d)",
                    entry.canonical_path,
                    entry.id,
                )
            return False
        except IntegrationError as e:
            log.warning("bazarr upload failed (%s); falling back to scan-disk", e)
            return False
        except OSError as e:
            log.warning("bazarr upload skipped (.srt read error: %s); fallback", e)
            return False

    async def _maybe_plex_partial_scan(self, video_canonical: str) -> None:
        """#71: best-effort media-server refresh trigger, fanned out over every
        CONFIGURED media server (Plex today; Jellyfin/Emby join via
        media_servers in later slices). Each server sees the file at its own
        mount path (translated internally by that server's client); we pass
        the resolved subarr-side full path and the fan-out handles the rest.

        Disabled cleanly when (a) no media server wired/configured, (b)
        PLEX_PARTIAL_SCAN_ENABLED=0. A single failing server never blocks the
        others (refresh_file_on_all is best-effort) and never raises into the
        completion loop."""
        servers = [s for s in self._media_servers if s and s.is_configured()]
        if not servers:
            return
        from .config import settings as _settings

        if not _settings.plex_partial_scan_enabled:
            return
        try:
            # #134: library-aware resolve (@slug/ heads).
            subarr_full = str(canonical_to_fs(video_canonical))
        except PathOutsideRootError:
            log.warning("media-server refresh skipped: unresolvable canonical %s", video_canonical)
            return
        from .integrations.media_server import refresh_file_on_all

        results = await refresh_file_on_all(servers, subarr_full)
        for r in results:
            log.info("media-server refresh fired: %s (ledger entry: %s)", r, video_canonical)

    def _run_aftercare(self, entry) -> None:
        """#156: judge the produced subtitle and record the result. Best-effort
        - a failure here must NEVER block completion / the loop."""
        if not getattr(self, "_aftercare", None):
            return
        try:
            srt_path = self._find_srt_sidecar(entry.canonical_path, getattr(entry, "queued_at", None))
            if not srt_path:
                return
            text = Path(srt_path).read_text(encoding="utf-8", errors="replace")
            try:
                duration_s = self._duration_lookup(entry.canonical_path)
            except Exception:  # noqa: BLE001 - probe lookup must not block judging
                duration_s = None
            ev = evaluate_subtitle(text, media_duration_s=duration_s)
            self._aftercare.record(
                canonical_path=entry.canonical_path,
                completed_at=time.time(),
                evaluation=ev,
                source=getattr(entry, "source", None) or "subgenscan",
            )
        except Exception as e:  # noqa: BLE001 - aftercare must never break completion
            log.warning("aftercare judging failed for %s: %s", getattr(entry, "canonical_path", "?"), e)

    def _run_retime(self, entry) -> None:
        """#359: re-time the produced .srt in place (extend over-CPS cues into
        the gap before the next cue) BEFORE aftercare + upload, so both see the
        improved sub. On by default; opt out with SUBARR_RETIME_ENABLED=0.
        Best-effort — a failure here must NEVER block completion. Writes only if
        changed."""
        from .config import settings as _settings

        if not _settings.retime_enabled:
            return
        try:
            queued_at = getattr(entry, "queued_at", None)
            srt_path = self._find_srt_sidecar(entry.canonical_path, queued_at)
            if not srt_path:
                return
            # #613: the picker falls back to an older sidecar when subgen wrote
            # nothing, and re-timing would rewrite a file subgen never produced.
            if (
                queued_at is not None
                and Path(srt_path).stat().st_mtime < float(queued_at) - SIDECAR_MTIME_SLACK_S
            ):
                log.info("not re-timing %s: its subtitle predates the job", entry.canonical_path)
                return
            text = Path(srt_path).read_text(encoding="utf-8", errors="replace")
            new_text = retime_srt(text)
            if new_text != text:
                Path(srt_path).write_text(new_text, encoding="utf-8")
                log.info("re-timed %s", entry.canonical_path)
        except Exception as e:  # noqa: BLE001 - re-timing must never break completion
            log.warning("re-time failed for %s: %s", getattr(entry, "canonical_path", "?"), e)

    def _maybe_forced_segment(self, entry) -> None:
        """#364: if the feature is enabled and a generator is wired, schedule a
        BACKGROUND forced-segment scan for this just-completed file. The
        generator re-checks the gate + scan cache internally, so this hook only
        schedules — it NEVER blocks completion and never raises. Best-effort:
        LOG the reason on any miss (the #416 lesson — don't swallow silently)."""
        runner = getattr(self, "_forced_segment", None)
        if runner is None:
            return
        from .config import settings as _settings

        if not _settings.forced_segment_enabled:
            return
        try:
            import asyncio

            # Retain a strong ref (GC-safe) and release it on completion so a
            # long at-import scan can never be silently cancelled mid-flight.
            t = asyncio.create_task(self._forced_segment_bg(entry.canonical_path))
            self._forced_segment_tasks.add(t)
            t.add_done_callback(self._forced_segment_tasks.discard)
        except RuntimeError as e:
            log.warning("forced-segment at-import: no running loop for %s: %s", entry.canonical_path, e)

    async def _forced_segment_bg(self, canonical_path: str) -> None:
        try:
            await self._forced_segment.process(canonical_path)
        except Exception as e:  # noqa: BLE001 - at-import scan must never break completion
            log.warning("forced-segment at-import scan failed for %s: %s", canonical_path, e)

    def _find_srt_sidecar(self, video_canonical: str, since: float | None = None) -> str | None:
        """Locate the .srt subgen wrote next to the video. See
        choose_srt_sidecar() for the ranking and why it is not just a glob.

        `since` is the job's queued_at (#613): siblings modified at or after it,
        less SIDECAR_MTIME_SLACK_S for clock skew between subarr and the share,
        are treated as this job's output."""
        try:
            # #134: library-aware resolve (@slug/ heads).
            full = canonical_to_fs(video_canonical)
            if not full.exists():
                return None
        except (OSError, PathOutsideRootError):
            return None
        stem = full.stem
        parent = full.parent
        # #558: literal names, never a glob -- `[...]` in a release name is a
        # character class to glob and hid the subtitle of 17% of one library.
        names = srt_sidecar_names(parent, stem)
        fresh = _fresh_names(parent, names, since) if since is not None else None
        chosen = choose_srt_sidecar(stem, names, fresh=fresh)
        return str(parent / chosen) if chosen else None

    async def _trigger_bazarr_scan(self, ledger_id: int, series_id: int, canonical_path: str) -> None:
        bz = self._bazarr_for(canonical_path)
        if not bz.is_configured():
            log.debug("bazarr not configured; skipping scan-disk trigger")
            return
        tid = await self._bazarr_task_for(bz)
        if tid is None:
            log.warning("no Bazarr scan-disk task id discovered; cannot trigger write-back")
            return
        try:
            await bz.trigger_task(tid)
            self._provenance.mark_bazarr_triggered(ledger_id)
            log.info("bazarr scan-disk triggered for series_id=%d via task %s", series_id, tid)
        except IntegrationError as e:
            log.warning("bazarr scan-disk trigger failed: %s", e)

    # _discover_bazarr_task removed (#161 P3): replaced by per-instance
    # _bazarr_task_for(bz), which caches the scan-disk task id keyed by instance.
