"""FastAPI app entry point."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles


class RevalidatingStaticFiles(StaticFiles):
    """Static files with path-aware Cache-Control (issue #138).

    Default = `no-cache`: the v1 HTML references its JS bundles by a fixed
    name with NO content hash, so any heuristic caching serves STALE UI
    after an update. `no-cache` forces an ETag revalidation each load —
    cheap 304s when unchanged, fresh bundle the instant it changes.
    Bundles (v1/home-hifi/*.bundle.js) and HTML therefore stay no-cache.

    Exception = a 1-week revalidated cache for assets that are either
    content-stable or change only with a version bump: pinned vendor JS,
    favicons, flag SVGs, and the OG card. NOT `immutable` (filenames have
    no hash, so we still want a conditional revalidation, just not on
    every navigation). `path` here is RELATIVE to the mount root (e.g.
    "v1/vendor/react.production.min.js") — no "/static" prefix, no leading
    slash — so the prefixes below are matched in that space."""

    # Long-cache, version-stable assets, matched against the mount-relative
    # path (starlette passes get_response a prefix-less path).
    _LONG_CACHE_PREFIXES = (
        "v1/vendor/",
        "v1/flags/",
        "v1/favicon-",
    )
    _LONG_CACHE_EXACT = (
        "v1/favicon.svg",
        "v1/og-card.png",
    )

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        norm = path.replace("\\", "/").lstrip("/")
        if norm in self._LONG_CACHE_EXACT or norm.startswith(self._LONG_CACHE_PREFIXES):
            resp.headers["Cache-Control"] = "max-age=604800, must-revalidate"
        else:
            resp.headers["Cache-Control"] = "no-cache"
        return resp


from . import __version__
from .completion_watcher import CompletionWatcher
from .jobs import register_trigger
from .config import settings
from .coverage_engine import IntegrationBundle
from .docker_client import DockerOps
from .enrichment import EnrichmentStore
from .integrations.llm import build_llm_client
from .pending_store import PendingStore
from .probe_store import ProbeStore
from .probe_walker import ProbeWalker
from .pending_feeder import PendingQueueFeeder
from .pending_queue import PendingQueueStore
from .provenance import ProvenanceStore, SOURCE_SUBGENSCAN
from .onboarding import OnboardingStore, install_is_configured
from .routers import (
    admin,
    aftercare as r_aftercare,
    api_keys as r_api_keys,
    auth as r_auth,
    arbiter as r_arbiter,
    arena as r_arena,
    arr_mediainfo as r_arr_mediainfo,
    audio_audit as r_audio_audit,
    audio_lang as r_audio_lang,
    bazarr_sync,
    blacklist as r_blacklist,
    browse,
    coverage,
    coverage_actions,
    discovery as r_discovery,
    household as r_household,
    languages as r_languages,
    providers as r_providers,
    vision as r_vision,
    enrichment as r_enrichment,
    forced_segment as r_forced_segment,
    per_file_task as r_per_file_task,
    gpu,
    home as r_home,
    instances as r_instances,
    integrations,
    libraries as r_libraries,
    logs,
    mode,
    onboarding as r_onboarding,
    probe as r_probe,
    provenance as r_provenance,
    queue,
    scan,
    schedule as r_schedule,
    sidecar as r_sidecar,
    subgen_setup as r_subgen_setup,
    subgen_workers as r_subgen_workers,
    telemetry as r_telemetry,
    updates as r_updates,
    vad as r_vad,
)
from . import arena_explain as _arena_explain
from . import subgen_handoff, subgen_worker_control, worker_restart
from .arena import AsrRunner
from .arena_service import ArenaService
from .arena_store import ArenaStore
from .aftercare_store import AfterCareStore
from .existing_audit_service import ExistingAuditService
from .scan_runner import PATH_STATUS_SKIPPED, ScanRunner
from .scan_store import ScanStore
from .crash_store import CrashStore
from .data_persistence import check_data_persistence
from .db_integrity import check_db_integrity
from .error_store import ErrorStore
from .log_ring import LogRing
from .task_health import TaskHealthStore
from .schedule_store import ScheduleStore
from .scheduler import Scheduler
from .single_process import check_single_process
from .subgen_caps import caps_from_json
from .subgen_client import SubgenClient
from .subgen_generations import GenerationStore
from .subgen_health import WorkerHealthBook
from .subgen_pool import SubgenPool, make_client_factory
from .subgen_workers import WorkerRegistry, owner_worker_id, storage_worker_id


# #157 gap-fill: the process-wide in-process log ring. Installed on the root
# logger by _apply_logging; the logs router reads it. None until installed.
LOG_RING: LogRing | None = None


def _apply_logging(debug: bool) -> None:
    """#157 gap-fill: configure logging levels from the SUBARR_DEBUG knob AND
    install the in-process LogRing on the root logger (idempotent).

    Off (default): today's behaviour byte-for-byte — root INFO, and the
    httpx/httpcore request loggers pinned to WARNING so the health/queue polls
    to subgen/sonarr/radarr/bazarr/tautulli/plex don't flood the log with
    "200 OK" lines and bury real signal.

    On: root -> DEBUG and httpx/httpcore UN-pinned (left at INFO) so request
    detail shows for "go nuts locally" debugging.
    """
    global LOG_RING
    root_level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(level=root_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # basicConfig is a no-op once a handler exists (e.g. after importlib.reload),
    # so set the root level explicitly too.
    logging.getLogger().setLevel(root_level)
    http_level = logging.INFO if debug else logging.WARNING
    logging.getLogger("httpx").setLevel(http_level)
    logging.getLogger("httpcore").setLevel(http_level)

    # Install the LogRing exactly once (importlib.reload re-runs this module).
    root = logging.getLogger()
    if not any(isinstance(h, LogRing) for h in root.handlers):
        LOG_RING = LogRing(level=logging.INFO)  # capture INFO+ so the live tail is useful
        root.addHandler(LOG_RING)
    else:
        LOG_RING = next(h for h in root.handlers if isinstance(h, LogRing))


_apply_logging(settings.debug)
log = logging.getLogger(__name__)


def _subgen_update_version(release_tag: str | None) -> str | None:
    """Current subarr-subgen version for the update check (#224 + dev-build
    guard). Only a real release tag (e.g. 'v2026.05.3-r9') is comparable to
    the repo's release tags. A `dev-<sha>` local/soak build (scripts/build.sh)
    or a missing tag is unreleased and uncomparable, so it resolves to None —
    the checker then shows the latest release but never claims an update,
    rather than falsely nagging an upgrade that points BACKWARD to the last
    release."""
    if not release_tag or release_tag.startswith("dev"):
        return None
    return release_tag


def _arena_fallback_lang(app_, media_path):
    """Arena fallback source language when Whisper robust detection is
    inconclusive: the file's KNOWN spoken/audio language.

    Tier 1 — the ffprobe audio-stream tag (probe_store).
    Tier 2 — coverage's `audio_langs`, which folds in arr mediaInfo. This
    catches files whose ffprobe audio track is UNTAGGED (language=null) but
    Sonarr/Radarr knows the spoken language (e.g. Black Wedding: ffprobe tag
    null, Sonarr original_language 'Serbian', but the audio is Norwegian — and
    coverage's AUDIO column correctly shows `nor`). We use audio_langs (the
    spoken track), NOT original_language (the show's production-language
    metadata, which can differ from what's actually spoken).

    Returns an ISO-639-1 code, or None (→ the herd's 'undetermined' bucket)."""
    from .langs import normalize_lang

    canon = (media_path or "").strip().lstrip("/")
    # Tier 0: a user's manual audio-lang verification (incl. one set via the
    # tuning-lab "set language" action) — ground truth, so a corrected file's
    # future sweeps auto-resolve.
    try:
        als = getattr(app_.state, "audio_lang", None)
        v = als.get(canon) if als is not None else None
        code = normalize_lang(getattr(v, "lang_code", None) or "")
        if code and code != "und":
            return code
    except Exception:
        pass
    # Tier 1: ffprobe audio-stream language tag.
    try:
        store = getattr(app_.state, "probe_store", None)
        pr = store.get(canon) if store is not None else None
        for a in getattr(pr, "audio", None) or []:
            code = normalize_lang(getattr(a, "language", None) or "")
            if code and code != "und":
                return code
    except Exception:
        pass
    # Tier 2: coverage's audio_langs (ffprobe + arr mediaInfo merged).
    try:
        cc = getattr(app_.state, "coverage_cache", None)
        snap = cc.get_cached() if cc is not None else None
        for it in getattr(snap, "items", None) or []:
            if it.get("file_canonical_path") == canon or it.get("canonical_path") == canon:
                for al in it.get("audio_langs") or []:
                    code = normalize_lang(al)
                    if code and code != "und":
                        return code
    except Exception:
        pass
    return None


def _arena_audio_tracks(app_, media_path):
    """The file's audio-TRACK languages (normalized ISO-639-1) from the ffprobe
    streams in probe_store. ≥2 distinct = a multi-track file (e.g. an original +
    a dub), which the Tuning Lab can only sweep ONE track of — surfaced as a
    'multitrack' advisory distinct from single-track bilingual content."""
    from .langs import normalize_lang

    out = []
    try:
        store = getattr(app_.state, "probe_store", None)
        pr = store.get((media_path or "").strip().lstrip("/")) if store is not None else None
        for a in getattr(pr, "audio", None) or []:
            out.append(normalize_lang(getattr(a, "language", None) or "") or None)
    except Exception:
        return []
    return out


def _walk_all_library_files():
    """#134: enumerate every video file across ALL library roots for the
    audio-audit deep scan. Yields (canonical, mtime|None); canonicals carry
    @slug/ heads for non-default libraries (fs_to_canonical). Unreachable
    roots are skipped, never abort the audit."""
    import os
    from pathlib import Path as _P

    from .paths import VIDEO_EXTS, fs_to_canonical

    seen: set[str] = set()
    for lib in settings.libraries:
        try:
            if not lib.fs_root.is_dir():
                continue
            walk = os.walk(lib.fs_root)
        except Exception:
            continue
        for dirpath, _dirs, files in walk:
            for fn in files:
                dot = fn.rfind(".")
                if dot < 0 or fn[dot:].lower() not in VIDEO_EXTS:
                    continue
                fp = os.path.join(dirpath, fn)
                try:
                    c = fs_to_canonical(_P(fp))
                except Exception:
                    continue
                if c in seen:
                    continue
                seen.add(c)
                try:
                    mt = os.stat(fp).st_mtime
                except OSError:
                    mt = None
                yield (c, mt)


@asynccontextmanager
async def lifespan(app_: FastAPI):
    # Schema migrations run BEFORE any store touches the DB. After they
    # complete the DB has the v1.0 baseline (+ any newer migrations). The
    # per-store init_schema() calls below become no-ops on a migrated DB
    # (CREATE TABLE IF NOT EXISTS); kept during the v0.x→v1.0 transition
    # so a half-deployed wheel can still self-heal. Remove the
    # init_schema() calls after v1.0 ships.
    from .migrate import run_migrations

    applied = run_migrations(settings.db_path)
    if applied:
        log.info("schema migrations applied this boot: %s", [m.name for m in applied])

    # #238: auth. Migrations (above) created the auth tables before we open the
    # store. settings + store live on app.state for the auth router + gate.
    from .auth_store import AuthStore

    app_.state.settings = settings
    app_.state.auth_store = AuthStore(settings.db_path)
    if settings.auth_reset:
        app_.state.auth_store.clear_credential()
        log.warning("SUBARR_AUTH_RESET set — cleared the stored credential; first-run setup will show.")

    # #260 login brute-force throttle + the trusted-proxy set used to resolve the
    # real client IP behind a reverse proxy. Parsed once here from env config.
    from .login_throttle import LoginThrottle, parse_cidrs

    app_.state.trusted_proxies = parse_cidrs(settings.trusted_proxies)
    app_.state.login_throttle = LoginThrottle(
        max_attempts=settings.login_max_attempts,
        window_s=settings.login_window_s,
        allowlist=parse_cidrs(settings.login_allowlist),
    )

    registry = WorkerRegistry()
    app_.state.subgen_workers = registry
    app_.state.worker_health = WorkerHealthBook()
    generations = GenerationStore(settings.db_path)
    app_.state.subgen_generations = generations
    generations.bump_all([w.id for w in registry.workers])
    for w in registry.workers:
        raw = generations.load_caps(w.id)
        if raw:
            caps = caps_from_json(raw)
            if caps is not None:
                app_.state.worker_health.seed_caps(w.id, caps)
    app_.state.subgen = SubgenPool(
        registry.workers,
        health=app_.state.worker_health,
        generations=generations,
        client_factory=make_client_factory(SubgenClient),
    )
    # Probe subgen capabilities once at boot. The result drives:
    #   - whether the header counter shows queue depth
    #   - whether completion_watcher polls /queue vs the provenance table
    #   - whether the scan-submit UI is enabled or shows "needs subarr-subgen"
    # Stored on app.state for the health endpoint + downstream gating.
    # #229: re-probed periodically by SubgenWatchdog (started further down)
    # so subgen restarts get detected; on restart, in-flight scan_store
    # entries can be reconciled as orphaned instead of pretending they
    # are still queued.
    app_.state.subgen_caps = await app_.state.subgen.probe_capabilities()
    app_.state.subgen_restart_detected_at = None
    app_.state.subgen_restart_from = None
    app_.state.subgen_restart_to = None
    # All schema is owned by migrations (run_migrations above, before any
    # store is constructed). Stores no longer self-create tables.
    app_.state.scans = ScanStore(settings.db_path)
    app_.state.scans.prune()  # #197: scan history, 180d
    # Anonymous error-class log for telemetry (schema via migration 006).
    app_.state.errors = ErrorStore(settings.db_path)
    app_.state.errors.prune()  # #197: telemetry reads 30d; keep 60d
    # #157 P2: sanitized fleet crash aggregates (type + module:line only).
    # Fed by TaskHealthStore.record_failure below; aggregated into the daily
    # ping as crash_counts_24h. Pruned on boot (error_events never was — don't
    # repeat that gap).
    app_.state.crashes = CrashStore(settings.db_path)
    app_.state.crashes.prune(days=30)
    # #157: per-loop health so a silently-crashing background task (the #79
    # class) surfaces instead of freezing quietly. Each supervised loop records
    # success/failure per cycle; /api/health/tasks + the header pill read it.
    app_.state.task_health = TaskHealthStore(settings.db_path, crash_recorder=app_.state.crashes.record)
    # #196: quick_check on boot — irreplaceable user data (verifications,
    # intents, provenance) lives in this one file, and corruption must be
    # loud (Health page + red pill), not silently half-working. Never blocks
    # boot on failure; milliseconds on healthy files.
    check_db_integrity(settings.db_path, app_.state.task_health)
    # #196/#202: warn loudly if /data isn't a persistent volume (recreate =
    # all verifications/intents lost + a fresh telemetry id). Verdict cached
    # for the telemetry data_persistent signal. None = unknown (not a container).
    app_.state.data_persistent = check_data_persistence(settings.db_path, app_.state.task_health)
    # #291: /data on a network FS (NFS/SMB) risks SQLite corruption — surface it
    # on the Health page (not just a log line), where users actually see it.
    from .data_persistence import check_network_fs

    app_.state.data_network_fs = check_network_fs(settings.db_path, app_.state.task_health)
    # #204: exactly one subarr process per database. The handle must live on
    # app.state — the flock dies with it. Second worker / second container on
    # the same /data → red Health task + loud log (we warn, never brick boot).
    app_.state.process_lock = check_single_process(settings.db_path, app_.state.task_health)
    # Seed the roster so all supervised loops show on the Health page from boot
    # (as "never run yet"), not only after their first cycle. Each loop's first
    # record_success/failure carries its real cadence and corrects these.
    for _tname, _tiv in (
        (
            "coverage-cache",
            600,
        ),  # 2x refresh interval — covers sleep + 60-90s build (see background_refresh_loop)
        ("dashboard-cache", 30),
        ("scheduler", 60),
        ("completion-watcher", 30),
        ("update-checker", 86400),
        ("subgen-watchdog", 30),
        ("queue-feeder", 5),  # #66/#116
        # #157 gap-fill: opt-in foreground walker. expected_interval_s=None so
        # the staleness branch never fires — an idle walker shows failures/streak
        # WITHOUT a false "stale" alarm, and sits on the unified Health roster.
        ("audio-audit", None),
        # #364: opt-in deep-scan walker. expected_interval_s=None (event-driven,
        # never "stale") — sits on the unified Health roster like audio-audit.
        ("forced-segment", None),
        # [#157] These five recorded health but were never seeded, so they only
        # appeared on the Health page AFTER their first success. A loop that
        # dies during startup, or never starts, therefore had no row at all —
        # a more silent failure than the #79 case this issue exists to prevent,
        # because #79 at least logged every cycle.
        #
        # telemetry is the one that matters: a real 24h loop. Its cadence is
        # given so the staleness branch works.
        ("telemetry", 86400),
        # The rest are one-shot startup checks. expected_interval_s=None so the
        # staleness branch never fires (same treatment as audio-audit): they
        # show "never run yet" if they never ran, with no false stale alarm.
        ("data-persistence", None),
        ("data-network-fs", None),
        ("db-integrity", None),
        ("single-process", None),
    ):
        app_.state.task_health.register(_tname, expected_interval_s=_tiv)

    def _record_scan_outcome(app_ref, canonical_path: str, status: str, detail: str) -> None:
        """[#468] Act on subgen's verdict for one path as soon as it arrives.

        Only SKIPPED is actionable here. OK and EMPTY are already handled by the
        existing completion and orphan paths, and ERROR must stay visible rather
        than being quietly dropped.

        Both halves matter. Removing the row alone leaves the depth slot
        reserved for the full INFLIGHT_GRACE_S, which is the part that actually
        idles the GPU.

        Note this deliberately acts on subgen's ANSWER, never on a locally
        predicted one. A bypass_skip job (#458) is submitted on purpose against
        subgen's own judgement; when subgen accepts it the status is OK, so it
        is untouched here. A local "looks already satisfied, drop it" check
        would have deleted exactly those jobs.
        """
        if status != PATH_STATUS_SKIPPED:
            return
        try:
            store = getattr(app_ref.state, "pending_queue", None)
            if store is not None and store.resolve_skipped(canonical_path):
                log.info(
                    "pending: resolved %s immediately (subgen skipped: %s)",
                    canonical_path,
                    detail or "no reason given",
                )
            feeder = getattr(app_ref.state, "queue_feeder", None)
            if feeder is not None:
                feeder.release_inflight(canonical_path)
        except Exception:  # noqa: BLE001 — must never cost a transcription
            log.debug("outcome recorder failed for %s", canonical_path, exc_info=True)

    app_.state.runner = ScanRunner(
        store=app_.state.scans,
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
        # Resolve subgen live so onboarding can swap the client without
        # restarting the runner.
        subgen_provider=lambda: app_.state.subgen,
        # Best-effort anonymous error-class recording for telemetry.
        error_recorder=lambda cls: app_.state.errors.record(cls),
        # [#468] subgen answers "skipped" in the /batch response, milliseconds
        # after submission. Without this the pending row waits out the 60s
        # orphan sweep and holds a depth slot for 30s of it, so a backlog of
        # already-satisfied files drains one slot at a time with the GPU idle.
        outcome_recorder=lambda canonical_path, status, detail: _record_scan_outcome(
            app_, canonical_path, status, detail
        ),
    )
    # #131 tuning-lab arena. Sweeps persist (SQLite) so history survives a
    # restart and feeds the federated tournament (#124). Reconcile any run that
    # was mid-flight when the process last died → error, so the UI never shows a
    # forever-spinning sweep. build_runner resolves subgen + caps LIVE (closure
    # over app_.state) so an onboarding client-swap or a subgen upgrade picked
    # up by the watchdog is reflected on the next run without a restart.
    app_.state.arena_store = ArenaStore(settings.db_path)
    _orphaned = app_.state.arena_store.reconcile_interrupted()
    if _orphaned:
        log.info("arena: marked %d interrupted sweep(s) as errored on boot", _orphaned)
    # #136: age-based retention — arena_runs is append-only and grows unbounded.
    # Prune sweeps older than the retention window on boot (0/negative disables).
    if settings.arena_retention_days > 0:
        import time as _time

        _cutoff = _time.time() - settings.arena_retention_days * 86400
        _pruned = app_.state.arena_store.prune_older_than(_cutoff)
        if _pruned:
            log.info(
                "arena: pruned %d sweep(s) older than %d days on boot", _pruned, settings.arena_retention_days
            )
    app_.state.arena = ArenaService(
        app_.state.arena_store,
        build_runner=lambda run: AsrRunner(
            app_.state.subgen,
            capabilities=getattr(app_.state, "subgen_caps", None),
            source_language=run.source_language,
            track=getattr(run, "track_index", 0),
        ),
        # ollama EXPLAINS the result in plain language (not scoring). Resolved
        # live so an onboarding ollama-config swap is picked up without restart.
        explainer=lambda result, media_path: _arena_explain.explain(
            result, media_path, getattr(app_.state, "llm", None)
        ),
        # Fallback source language when Whisper robust detection is inconclusive:
        # the file's KNOWN audio language from the ffprobe tag (probe_store).
        # Resolved live (probe_store is created later in lifespan; this closure
        # runs only at sweep time, by which point it exists).
        lang_fallback=lambda media_path: _arena_fallback_lang(app_, media_path),
        # Audio-track languages → 'multitrack' advisory (original + dub etc.).
        track_info=lambda media_path: _arena_audio_tracks(app_, media_path),
        subgen_provider=lambda: app_.state.subgen,
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
    )
    app_.state.docker = DockerOps()
    app_.state.integrations = IntegrationBundle()
    app_.state.provenance = ProvenanceStore(settings.db_path)
    # #156: construct aftercare store before CompletionWatcher so it can be
    # passed in directly (watcher judges each completed job's .srt on the fly).
    app_.state.aftercare = AfterCareStore(settings.db_path)
    app_.state.aftercare.prune()  # #197: 365d, never touches unreviewed flags
    # #216: library-wide audit of EXISTING external subs, single-flight bg task.
    app_.state.existing_audit = ExistingAuditService(
        aftercare_store=app_.state.aftercare,
        provenance=app_.state.provenance,
        libraries=settings.libraries,
    )

    def _probe_duration_lookup(canonical: str) -> float | None:
        """#216: the file's ffprobe duration for aftercare's sync-overrun
        signal. Resolved live — probe_store is constructed later in lifespan
        (same pattern as the arena fallback-lang closure above)."""
        try:
            store = getattr(app_.state, "probe_store", None)
            pr = store.get((canonical or "").strip().lstrip("/")) if store is not None else None
            return getattr(pr, "duration_s", None)
        except Exception:
            return None

    app_.state.watcher = CompletionWatcher(
        provenance=app_.state.provenance,
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
        # Resolve clients live so onboarding can swap them without
        # restarting the watcher. bundle_provider supplies bazarr + the
        # Plex client (Plex fires partial-scan when the sidecar lands,
        # closing the Apple TV loop without waiting for Plex's periodic
        # full library scan).
        bundle_provider=lambda: app_.state.integrations,
        subgen_provider=lambda: app_.state.subgen,
        aftercare_store=app_.state.aftercare,
        duration_lookup=_probe_duration_lookup,
        generations=getattr(app_.state, "subgen_generations", None),
        worker_caps_provider=lambda wid: app_.state.subgen.caps(wid),
    )
    app_.state.watcher._health = app_.state.task_health  # #157 supervision
    app_.state.watcher.start()
    register_trigger(app_.state, "completion-watcher", app_.state.watcher.run_once)  # #252
    app_.state.schedule = ScheduleStore(settings.db_path)

    # #66/#116: queue authority. subarr's pending queue + a depth-aware feeder
    # that drains it into subgen one job at a time (single-file /batch, reusing
    # the scan_store/runner/provenance plumbing so completion tracking is
    # unchanged). Idle until producers route through it (later slice) — starting
    # it now just activates the supervised loop. target_depth + pause read live
    # from the auto-queue rules so the API can toggle them without a restart.
    app_.state.pending_queue = PendingQueueStore(settings.db_path)
    # #674: one hand-off coordinator, shared by the feeder's orphan sweep and
    # the watchdog's restart / gone-worker hooks.
    app_.state.handoff_coordinator = subgen_handoff.HandoffCoordinator(
        db_path=settings.db_path,
        pending=app_.state.pending_queue,
        pool=app_.state.subgen,
        registry=app_.state.subgen_workers,
        generations=app_.state.subgen_generations,
    )

    async def _rebuild_subgen_pool() -> None:
        old = app_.state.subgen
        app_.state.subgen = SubgenPool(
            app_.state.subgen_workers.workers,
            health=app_.state.worker_health,
            generations=app_.state.subgen_generations,
            client_factory=make_client_factory(SubgenClient),
        )
        try:
            await old.aclose()
        except Exception as exc:  # noqa: BLE001 — closing the old pool is best-effort
            log.warning("closing old subgen pool failed: %s", exc)

    app_.state.worker_control = subgen_worker_control.WorkerControl(
        registry=app_.state.subgen_workers,
        pool_provider=lambda: app_.state.subgen,
        pending=app_.state.pending_queue,
        coordinator=app_.state.handoff_coordinator,
        on_pool_change=_rebuild_subgen_pool,
        probe_now=lambda wid: app_.state.subgen_watchdog.probe_worker_now(wid),
    )

    async def _feeder_submit(job) -> None:
        # #573/#570: decide the language here, at submit, for every producer.
        # The scheduler, backfill and folder scans enqueue without one, so their
        # jobs used to reach subgen with no override at all. A job that already
        # carries a decision keeps it. Off the loop: it may stat the share.
        from .submission_language import resolve_for_job

        # #674: the feeder sets the chosen worker on a copy of the job (owner
        # form). Storage form: None = primary (D1).
        storage = storage_worker_id(getattr(job, "worker_id", None))
        subgen_obj = getattr(app_.state, "subgen", None)
        pool_aware = hasattr(subgen_obj, "worker")
        pool_multi = bool(pool_aware and hasattr(subgen_obj, "multi") and subgen_obj.multi())
        if not pool_aware or (storage is None and not pool_multi):
            dispatch_caps = getattr(app_.state, "subgen_caps", None)
        else:
            dispatch_caps = subgen_obj.caps(owner_worker_id(storage))

        decision = await asyncio.to_thread(
            resolve_for_job,
            job,
            store=getattr(app_.state, "audio_lang", None),
            caps=dispatch_caps,
            probe_store=getattr(app_.state, "probe_store", None),
        )
        # #633: the Whisper task per file (a job's own `task` wins; a folder may
        # expand to several paths). Off the loop: it stats files and reads the
        # probe store. Inert, and byte-for-byte today's submit, unless the
        # setting is on and the connected subgen advertises what it needs.
        from .submission_language import plan_job_dispatch

        paths, path_tasks = await asyncio.to_thread(
            plan_job_dispatch,
            job,
            decision,
            caps=dispatch_caps,
            probe_store=getattr(app_.state, "probe_store", None),
            enabled=settings.per_file_task_enabled,
            wanted=settings.per_file_task_wanted,
        )
        scan = app_.state.scans.create(paths, reverse=False, worker_id=storage)
        app_.state.runner.start(
            scan,
            audio_language_override=decision.override,
            ignore_forced=job.ignore_forced,
            bypass_skip=decision.bypass_skip,
            path_tasks=path_tasks,
            worker_id=storage,
        )
        # #674: the generation the worker is at now; a later bump means the job
        # was arbitrated (handed off) while it sat in the queue. Best-effort: a
        # generation read that raises is logged and records None, never blocks
        # the submit.
        generations = getattr(app_.state, "subgen_generations", None)
        if generations is None:
            gen = None
        else:
            try:
                gen = generations.get(owner_worker_id(storage))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "feeder submit: generation read failed for worker %s: %s",
                    owner_worker_id(storage),
                    exc,
                )
                gen = None
        # Full provenance (series_id carried on the job) so completion_watcher
        # fires Bazarr's scan-disk task the moment subgen finishes (#66/#116 s6).
        app_.state.provenance.record(
            canonical_path=job.canonical_path,
            scan_id=scan.id,
            source=SOURCE_SUBGENSCAN,
            series_id=job.series_id,
            sonarr_episode_id=job.sonarr_episode_id,
            radarr_movie_id=job.radarr_movie_id,  # #368: movie upload provenance
            worker_id=storage,
            submitted_generation=gen,
        )

    def _feeder_adopt(job, worker_id) -> None:
        # #674: adopting a job already in a worker's queue always writes a
        # ledger row (today's adopt branch wrote none). worker_id is the
        # owner form; D1 converts it to the storage form.
        generations = getattr(app_.state, "subgen_generations", None)
        gen = None
        if generations is not None:
            try:
                gen = generations.get(owner_worker_id(worker_id))
            except Exception as exc:  # noqa: BLE001 — generation reads are best-effort
                log.warning(
                    "feeder adopt: generation read failed for worker %s: %s",
                    owner_worker_id(worker_id),
                    exc,
                )
        app_.state.provenance.record(
            canonical_path=job.canonical_path,
            scan_id=None,
            source=SOURCE_SUBGENSCAN,
            series_id=job.series_id,
            sonarr_episode_id=job.sonarr_episode_id,
            radarr_movie_id=job.radarr_movie_id,
            worker_id=storage_worker_id(worker_id),
            submitted_generation=gen,
        )

    app_.state.queue_feeder = PendingQueueFeeder(
        store=app_.state.pending_queue,
        subgen_provider=lambda: app_.state.subgen,
        submit_job=_feeder_submit,
        target_depth_provider=lambda: app_.state.schedule.get_rules().queue_target_depth,
        paused_provider=lambda: app_.state.schedule.get_rules().queue_paused,
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
        arena_inflight_provider=lambda: app_.state.arena.inflight_count(),
        worker_caps_provider=lambda wid: app_.state.subgen.caps(wid),
        adopt_recorder=_feeder_adopt,
        generations=getattr(app_.state, "subgen_generations", None),
        handoff_coordinator=app_.state.handoff_coordinator,
        worker_control=app_.state.worker_control,
    )
    app_.state.queue_feeder._health = app_.state.task_health  # #157 supervision
    app_.state.queue_feeder.start()

    app_.state.llm = build_llm_client()
    # #119: last-known ollama reachability, populated by the integrations-
    # health probe (GET /api/integrations/health). None until first probe;
    # telemetry gates "ollama configured" on this real signal instead of
    # the defaulted OLLAMA_URL (non-empty on every install).
    app_.state.ollama_probe_result = None
    # v1.1-O Layer 4: user audio-language verifications (manual review queue).
    from .audio_lang_store import AudioLangStore

    app_.state.audio_lang = AudioLangStore(settings.db_path)
    # v1.1 ARCH: coverage cache + background refresh (kills 60-90s page loads).
    from .coverage_cache import CoverageCache, background_refresh_loop
    from .coverage_cache import make_refresh_trigger as make_coverage_refresh_trigger

    app_.state.coverage_cache = CoverageCache(settings.db_path)
    app_.state.coverage_cache.load()  # warm in-memory mirror; table via migrations
    # v1.1 ARCH: dashboard cache (30s refresh, in-memory only).
    from .dashboard_cache import DashboardCache, background_refresh_loop as dash_refresh_loop

    app_.state.dashboard_cache = DashboardCache()
    app_.state.enrichment = EnrichmentStore(settings.db_path)
    try:
        app_.state.enrichment.requeue_unparseable()
    except Exception:
        log.exception("enrichment: requeue of unparseable rows failed")
    app_.state.probe_store = ProbeStore(settings.db_path)
    app_.state.probe_walker = ProbeWalker(app_.state.probe_store)
    # #155 phase 2: library-wide audio-language audit walker. OPT-IN (started
    # only via POST /api/audio-audit/start) + throttled + GPU-polite (yields to
    # live tuning-lab sweeps). The worklist is the coverage snapshot's files
    # that have a known audio tag; busy_check reports active arena sweeps.
    from .audio_audit import AudioAuditWalker
    from .audio_audit_store import AudioAuditStore
    from .langs import normalize_lang as _normalize_lang

    def _safe_mtime(canonical: str):
        # File mtime makes the walk resumable (a re-scan skips unchanged files).
        # Best-effort: a missing/unreadable file just gets None (always re-checked).
        try:
            from .paths import canonical_to_fs as _c2fs

            return _c2fs(canonical).stat().st_mtime
        except Exception:
            return None

    def _coverage_tag_map():
        # {canonical_path: tag_lang} for files the coverage snapshot knows — used
        # to give library-scope files a tag (so mislabel can fire) when one exists.
        cc = getattr(app_.state, "coverage_cache", None)
        snap = cc.get_cached() if cc is not None else None
        out = {}
        for it in (snap.items if snap is not None else None) or []:
            c = it.get("file_canonical_path") or it.get("canonical_path")
            audio = it.get("audio_langs") or []
            if c and audio:
                tag = _normalize_lang(audio[0])
                if tag:
                    out[c] = tag
        return out

    def _coverage_worklist():
        # Default scope: the tracked coverage set, files with a known audio tag.
        cc = getattr(app_.state, "coverage_cache", None)
        snap = cc.get_cached() if cc is not None else None
        if snap is None:
            return []
        out = []
        seen = set()
        for it in snap.items or []:
            c = it.get("file_canonical_path") or it.get("canonical_path")
            audio = it.get("audio_langs") or []
            if not c or not audio or c in seen:
                continue
            tag = _normalize_lang(audio[0])
            if not tag:
                continue
            seen.add(c)
            out.append((c, tag, _safe_mtime(c)))
        return out

    def _library_worklist():
        # Opt-in deep scan: every video file across ALL library roots (#134),
        # not just the tracked set. Tags come from coverage where known (else
        # None → bilingual/multitrack still detected, mislabel needs a tag to
        # disagree with).
        tag_map = _coverage_tag_map()
        return [(c, tag_map.get(c), mt) for c, mt in _walk_all_library_files()]

    def _audit_worklist(scope: str = "coverage"):
        return _library_worklist() if scope == "library" else _coverage_worklist()

    def _audit_busy():
        arena = getattr(app_.state, "arena", None)
        if arena is None:
            return False
        try:
            return any(r.status in ("running", "queued", "pending") for r in arena.list())
        except Exception:
            return False

    app_.state.audio_audit_store = AudioAuditStore(settings.db_path)
    app_.state.audio_audit = AudioAuditWalker(
        app_.state.subgen,
        app_.state.audio_audit_store,
        worklist=_audit_worklist,
        probe_store=app_.state.probe_store,
        busy_check=_audit_busy,
        audio_lang=app_.state.audio_lang,
    )
    app_.state.audio_audit._health = app_.state.task_health  # #157 supervision

    # #364: forced-segment deep-scan pipeline (opt-in; OFF by default). Store +
    # generator + walker + at-import hook. LID + translate are bound to the subgen
    # client. Slice 1 ships Branch B ONLY (clip uploaded to subgen /asr for LID):
    # it works for every deployment (co-located OR remote subgen, no shared fs).
    # The cheap path-based Branch A needs subgen-visible-scratch plumbing to
    # resolve clips, and slice 2's LOCAL LID model supersedes the subgen-LID
    # mechanism entirely — so we pass subgen_scratch_prefix=None (→ Branch B) and
    # don't expose a Branch-A selector that would only half-work.
    from . import lid as _lid
    from .forced_segment import ForcedSegmentParams, qualifies_for_forced_segment
    from .forced_segment_lid import LocalLidBackend
    from .forced_segment_service import (
        ForcedSegmentGenerator,
        ForcedSegmentWalker,
        subgen_lid,
        subgen_translate,
    )
    from .forced_segment_store import ForcedSegmentScanStore
    from .media_probe import audio_lang_summary, english_track_summary

    # #364 slice 2: prefer the local silero-lang95 backend over the per-utterance
    # subgen LID path (Branch B) when the model is available. Guarded on
    # forced_segment_enabled so a disabled install never triggers a model pull.
    # One shared params instance keeps the LID gate, the merge/arbiter logic, and
    # the gate predicate from ever desyncing.
    _fs_params = ForcedSegmentParams()
    _local_lid = None
    # ensure_available() may do a blocking, checksum-verified model download on
    # first enable — run it off the event loop so startup never freezes the single
    # uvicorn loop (feedback_subarr-event-loop-blocking).
    if settings.forced_segment_enabled and await asyncio.to_thread(_lid.ensure_available):
        _local_lid = LocalLidBackend(params=_fs_params)
        log.info("forced-segment: local silero-lang95 LID active")
    elif settings.forced_segment_enabled:
        log.info("forced-segment: silero-lang95 unavailable — using subgen LID fallback")

    app_.state.forced_segment_store = ForcedSegmentScanStore(settings.db_path)

    async def _fs_lid(clip_path, subgen_clip_path, _span):
        # subgen_clip_path is always None in slice 1 (scratch prefix disabled) ->
        # subgen_lid takes the Branch B upload path. Kept in the signature so
        # slice 2 can re-enable the cheap path without a wiring change.
        return await subgen_lid(app_.state.subgen, clip_path, subgen_clip_path=subgen_clip_path)

    async def _fs_translate(clip_path, _span):
        return await subgen_translate(app_.state.subgen, clip_path)

    def _fs_gate(canonical: str):
        # Resolve gate inputs from stores already built above. Cheap: probe cache
        # (audio + duration + embedded-forced), audio-lang store (#357 lang_class),
        # and a disk check for an existing .forced.en.srt sidecar.
        from .paths import PathOutsideRootError as _PORE
        from .paths import canonical_to_fs as _c2fs

        pr = None
        try:
            pr = app_.state.probe_store.get(canonical)
        except Exception:
            pr = None
        audio_langs = audio_lang_summary(pr) if pr is not None else []
        embedded_en = english_track_summary(pr) if pr is not None else None
        duration_s = getattr(pr, "duration_s", None) if pr is not None else None
        size = None
        has_sidecar = False
        try:
            fs = _c2fs(canonical)
            if fs.exists():
                size = fs.stat().st_size
                # [#475] Accept either order. This used to hardcode
                # ".forced.en.srt", so a user who renamed to the Bazarr-visible
                # form had this gate report "no forced sub" and subarr would
                # regenerate one beside it.
                from .forced_segment import is_forced_sidecar_for

                has_sidecar = any(
                    f.is_file() and is_forced_sidecar_for(f.name, fs.stem, "en") for f in fs.parent.iterdir()
                )
        except (_PORE, OSError):
            pass
        lang_class = "single"
        try:
            v = app_.state.audio_lang.get(canonical.lstrip("/"))
            if v is not None:
                lang_class = getattr(v, "lang_class", "single")
        except Exception:
            lang_class = "single"
        ok, reason = qualifies_for_forced_segment(
            audio_langs=audio_langs,
            embedded_en=embedded_en,
            lang_class=lang_class,
            has_forced_sidecar=has_sidecar,
            duration_s=duration_s,
            params=_fs_params,
        )
        return ok, reason, duration_s, size

    app_.state.forced_segment_gen = ForcedSegmentGenerator(
        subgen=app_.state.subgen,
        scan_store=app_.state.forced_segment_store,
        params=_fs_params,
        lid_fn=_fs_lid,
        translate_fn=_fs_translate,
        gate_fn=_fs_gate,
        aftercare_store=getattr(app_.state, "aftercare", None),
        subgen_scratch_prefix=None,  # #364 slice 1: Branch B only (see above)
        local_lid=_local_lid,  # #364 slice 2: local silero-lang95 backend, or None
    )
    app_.state.forced_segment = ForcedSegmentWalker(
        generator=app_.state.forced_segment_gen,
        worklist=lambda scope="library": [c for c, _mt in _walk_all_library_files()],
        busy_check=_audit_busy,  # reuse the arena-busy check (GPU-polite)
    )
    app_.state.forced_segment._health = app_.state.task_health  # #157 supervision
    app_.state.watcher._forced_segment = app_.state.forced_segment_gen  # at-import hook

    app_.state.pending = PendingStore(settings.db_path)
    app_.state.pending.prune()  # #197: resolved walks 30d; pending never pruned
    app_.state.onboarding = OnboardingStore(settings.db_path)
    app_.state.scheduler = Scheduler(
        schedule_store=app_.state.schedule,
        # Resolve the bundle live so onboarding can swap clients without
        # restarting the scheduler.
        bundle_provider=lambda: app_.state.integrations,
        scan_store=app_.state.scans,
        runner=app_.state.runner,
        provenance=app_.state.provenance,
        probe_walker=app_.state.probe_walker,
        pending_store=app_.state.pending,
        pending_queue=app_.state.pending_queue,  # #66/#116 slice 6
        # #79: live caps so the coverage_walk forced-only-EN gate tracks the
        # runtime IGNORE_FORCED_SUBTITLES value.
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
    )
    app_.state.scheduler._health = app_.state.task_health  # #157 supervision
    app_.state.scheduler.start()

    # v1.1 ARCH: start the coverage-cache background refresh loop.
    # Independent of the coverage_walk schedule (much heavier); this one
    # is purely "keep the page snappy". Default 5-min tick.
    # #252: build the run-now trigger and register it BEFORE create_task, so
    # there is no window where the button renders and no trigger exists. The
    # loop is handed the same object, so button and schedule cannot drift.
    _coverage_trigger = make_coverage_refresh_trigger(
        app_.state.coverage_cache,
        bundle_provider=lambda: app_.state.integrations,
        probe_store=app_.state.probe_store,
        audio_lang_store=app_.state.audio_lang,
        probe_walker=app_.state.probe_walker,
        caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
    )
    register_trigger(app_.state, "coverage-cache", _coverage_trigger)
    app_.state.coverage_cache_task = asyncio.create_task(
        background_refresh_loop(
            cache=app_.state.coverage_cache,
            refresh=_coverage_trigger,
            health=app_.state.task_health,  # #157
        )
    )
    # Dashboard cache background refresh — passes a build closure that
    # reuses the existing /api/home/dashboard internals.
    from .routers.home import _build_dashboard as _dash_build

    def _dash_build_fn():
        return _dash_build(app_.state)

    register_trigger(  # #252, eagerly for the same reason as coverage-cache
        app_.state, "dashboard-cache", lambda: app_.state.dashboard_cache.refresh(_dash_build_fn)
    )
    app_.state.dashboard_cache_task = asyncio.create_task(
        dash_refresh_loop(
            cache=app_.state.dashboard_cache,
            build_fn=_dash_build_fn,
            health=app_.state.task_health,  # #157
        )
    )

    # Event-loop stall detector — logs a WARNING when synchronous work blocks
    # the loop (the class of bug that freezes every concurrent request at once).
    from .loop_lag import monitor_event_loop_lag

    app_.state.loop_lag_task = asyncio.create_task(monitor_event_loop_lag())

    # Update notification poller — once-per-24h GitHub release check
    # cached to update_checks table. Backs /api/updates which the UI
    # consumes for the header pill + Home tile + Settings panel.
    #
    # #108: the patch-stack revision (subarr_subgen_patch_rev = 'v4.7')
    # is the version we compare against coaxk/subarr-subgen release
    # tags. Previously we sent subgen_caps.version (the UPSTREAM subgen
    # version, e.g. '2026.05.3') which is meaningful for vanilla subgen
    # but never matches the patch-stack tags — so users running an old
    # patch level never saw an update notification. Fall back to the
    # upstream version when running vanilla subgen (no patch_rev), and
    # to None when subgen is unreachable.
    _subgen_caps = getattr(app_.state, "subgen_caps", None)
    # #224: the #108 comparison broke when subarr-subgen's tagging moved
    # from patch-rev style (v4.x) to date style (v2026.05.3-rN) — the
    # patch_rev can never string-match a tag, so every install (including
    # a fully-current one) showed a permanent fake "update available".
    # Trust rule: only claim a current version when subgen reports its
    # actual RELEASE TAG (`release_tag` in caps, shipped by subarr-subgen
    # r9+). Unknown current → the checker shows the latest release but
    # never claims an update (missed_releases/update_available both treat
    # None as "don't guess"). Vanilla subgen comparison is equally broken
    # against our repo's tags — #223 redoes that flow properly.
    _subgen_current = _subgen_update_version(
        getattr(_subgen_caps, "release_tag", None) if _subgen_caps else None
    )
    from .update_checker import (
        DEFAULT_PRODUCTS,
        VANILLA_SUBGEN_PRODUCT,
        VANILLA_SUBGEN_RAW_URL,
        VANILLA_SUBGEN_REPO,
        UpdateChecker,
    )

    # #223: show ONE subgen-family row matched to the CONNECTED subgen. Vanilla
    # McCloudS/subgen has no releases, so it can't use the Atom feed — route it
    # through the version-constant path against its installed version. When the
    # build is our subarr-subgen (or subgen is unreachable, where the default
    # image is the safe assumption), keep the Atom-feed product.
    _is_vanilla = _subgen_caps is not None and getattr(_subgen_caps, "is_subarr_subgen", True) is False
    if _is_vanilla:
        products = {
            "subarr": DEFAULT_PRODUCTS["subarr"],
            VANILLA_SUBGEN_PRODUCT: VANILLA_SUBGEN_REPO,
        }
        vanilla_products = {VANILLA_SUBGEN_PRODUCT: VANILLA_SUBGEN_RAW_URL}
        current_versions = {
            "subarr": __version__,
            # the upstream version subgen reports via its API (e.g. '2026.06.4')
            VANILLA_SUBGEN_PRODUCT: getattr(_subgen_caps, "version", None),
        }
    else:
        products = DEFAULT_PRODUCTS
        vanilla_products = None
        current_versions = {
            "subarr": __version__,
            "subarr-subgen": _subgen_current,
        }
    app_.state.update_checker = UpdateChecker(
        db_path=settings.db_path,
        products=products,
        current_version_resolver=current_versions,
        vanilla_products=vanilla_products,
    )
    app_.state.update_checker._health = app_.state.task_health  # #157 supervision
    app_.state.update_checker.start()

    # #229: subgen identity watchdog. Periodically re-probes subgen's
    # /queue + /status to detect restarts (patch_rev or version change).
    # On restart, stamps app.state.subgen_restart_detected_at so the
    # queue UI can surface the event + reconcile orphaned scan_store
    # entries. Reconciliation hook lives on the watchdog so this module
    # stays decoupled from scan_store + watcher details.
    from .subgen_watchdog import SubgenWatchdog, grace_from_env

    async def _on_worker_restart(worker_id, old_caps, new_caps, detected_at):
        if worker_id == "primary":
            app_.state.subgen_restart_detected_at = detected_at
            app_.state.subgen_restart_from = {
                "patch_rev": getattr(old_caps, "subarr_subgen_patch_rev", None),
                "version": getattr(old_caps, "version", None),
            }
            app_.state.subgen_restart_to = {
                "patch_rev": getattr(new_caps, "subarr_subgen_patch_rev", None),
                "version": getattr(new_caps, "version", None),
            }
        # #229 phase 2 / #674: reconcile orphaned scan_store entries for THIS
        # worker (and, in a multi-worker pool, hand off its lost submitted
        # jobs first). See worker_restart.reconcile_worker_restart.
        await worker_restart.reconcile_worker_restart(
            worker_id=worker_id,
            detected_at=detected_at,
            subgen=app_.state.subgen,
            scans=app_.state.scans,
            provenance=app_.state.provenance,
            pending=app_.state.pending_queue,
            coordinator=app_.state.handoff_coordinator,
        )

    async def _on_worker_gone(worker_id):
        # #674: a worker unreachable past the grace has its SUBMITTED jobs
        # handed off (or held) per the arbiter's decision table.
        await worker_restart.hand_off_gone_worker(
            worker_id=worker_id,
            subgen=app_.state.subgen,
            coordinator=app_.state.handoff_coordinator,
        )

    def _get_caps():
        return getattr(app_.state, "subgen_caps", None)

    def _set_caps(c):
        app_.state.subgen_caps = c

    app_.state.subgen_watchdog = SubgenWatchdog(
        # Resolve subgen live so onboarding reload doesn't leave the
        # watchdog probing the closed boot client.
        subgen_provider=lambda: app_.state.subgen,
        get_caps=_get_caps,
        set_caps=_set_caps,
        on_worker_restart=_on_worker_restart,
        on_worker_gone=_on_worker_gone,
        book=getattr(app_.state, "worker_health", None),
        generations=getattr(app_.state, "subgen_generations", None),
        grace_s=grace_from_env(),
    )
    app_.state.subgen_watchdog._health = app_.state.task_health  # #157 supervision
    app_.state.subgen_watchdog.start()
    # #252 run-now. Telemetry (#479) says half of genuine installs report
    # subgen unreachable, so an on-demand re-probe is the button those users
    # want rather than waiting out the interval.
    register_trigger(app_.state, "subgen-watchdog", app_.state.subgen_watchdog.run_once)

    # Anonymous telemetry — ON by default per v1.0 product decision.
    # Opt-out one-click in Settings. Stats published publicly at
    # subarr.com/stats so users see what we see.
    from .telemetry import TelemetryCollector, make_default_stats_provider

    async def _refresh_subgen_caps() -> None:
        # #202: re-probe subgen right before a telemetry send so subgen_kind is
        # current, not the boot/default-URL snapshot. Best-effort (the collector
        # already wraps this in try/except).
        subgen = getattr(app_.state, "subgen", None)
        if subgen is not None:
            app_.state.subgen_caps = await subgen.probe_capabilities()

    app_.state.telemetry = TelemetryCollector(
        db_path=settings.db_path,
        endpoint=settings.telemetry_endpoint,
        subarr_version=__version__,
        stats_provider=make_default_stats_provider(app_.state),
        subgen_caps_provider=lambda: getattr(app_.state, "subgen_caps", None),
        subgen_caps_refresher=_refresh_subgen_caps,
    )
    app_.state.telemetry._health = app_.state.task_health  # #289 supervision
    app_.state.telemetry.start()

    # Tier-2 docker discovery for the onboarding wizard. Optional —
    # disabled if neither SUBARR_DOCKER_PROXY_URL nor a socket path
    # is configured. The wizard probes via GET /api/discovery and
    # gracefully falls back to manual entry when unavailable.
    # #524: a mounted /var/run/docker.sock counts too. It already made the
    # Logs page work; auto-detect said "not configured" on the same mount.
    from .docker_discovery import DockerDiscovery, resolve_discovery_endpoint

    ep = resolve_discovery_endpoint(settings)
    if ep is not None:
        app_.state.docker_discovery = DockerDiscovery(
            base_url=ep["endpoint"] if ep["kind"] == "proxy" else None,
            unix_socket=ep["endpoint"] if ep["kind"] == "socket" else None,
        )
        log.info("docker discovery enabled (transport=%s, via %s)", ep["kind"], ep["source"])
    else:
        app_.state.docker_discovery = None

    try:
        yield
    finally:
        if app_.state.docker_discovery is not None:
            await app_.state.docker_discovery.aclose()
        await app_.state.telemetry.stop()
        await app_.state.update_checker.stop()
        try:
            await app_.state.subgen_watchdog.stop()
        except (AttributeError, Exception):
            pass
        await app_.state.probe_walker.aclose()
        try:
            await app_.state.audio_audit.aclose()
        except (AttributeError, Exception):
            pass
        try:
            await app_.state.forced_segment.aclose()
        except (AttributeError, Exception):
            pass
        try:
            await app_.state.arena.aclose()  # cancel + await in-flight sweeps before store close
        except (AttributeError, Exception):
            pass
        await app_.state.scheduler.stop()
        try:
            app_.state.coverage_cache_task.cancel()
            await app_.state.coverage_cache_task
        except (asyncio.CancelledError, AttributeError):
            pass
        try:
            app_.state.dashboard_cache_task.cancel()
            await app_.state.dashboard_cache_task
        except (asyncio.CancelledError, AttributeError):
            pass
        try:
            app_.state.loop_lag_task.cancel()
            await app_.state.loop_lag_task
        except (asyncio.CancelledError, AttributeError):
            pass
        await app_.state.watcher.stop()
        try:
            await app_.state.queue_feeder.stop()  # #66/#116
        except (AttributeError, Exception):
            pass
        await app_.state.runner.aclose()
        await app_.state.subgen.aclose()
        subgen_generations = getattr(app_.state, "subgen_generations", None)
        if subgen_generations is not None:
            subgen_generations.close()
        await app_.state.integrations.aclose()
        await app_.state.llm.aclose()
        app_.state.scans.close()
        app_.state.errors.close()
        app_.state.task_health.close()  # #157
        app_.state.provenance.close()
        app_.state.schedule.close()
        try:
            app_.state.pending_queue.close()  # #66/#116
        except (AttributeError, Exception):
            pass
        app_.state.enrichment.close()
        app_.state.probe_store.close()
        try:
            app_.state.audio_audit_store.close()
        except (AttributeError, Exception):
            pass
        try:
            app_.state.forced_segment_store.close()
        except (AttributeError, Exception):
            pass
        app_.state.pending.close()
        app_.state.onboarding.close()
        try:
            app_.state.arena_store.close()
        except (AttributeError, Exception):
            pass
        try:
            app_.state.aftercare.close()  # #156
        except (AttributeError, Exception):
            pass
        app_.state.docker.close()


app = FastAPI(title="subarr", version=__version__, lifespan=lifespan)

# Middleware stack (#138). Starlette wraps the LAST-added middleware
# OUTERMOST, so registration order below is the REVERSE of execution
# order. Target, from the wire inward:
#   BasicAuth -> ApiKey -> Csrf -> SecurityHeaders -> GZip -> routes
# so register inward-first: GZip, SecurityHeaders, Csrf, ApiKey, BasicAuth.
#   - GZip compresses route/static bodies >=1KB (text/JSON/JS/CSS).
#   - SecurityHeaders stamps CSP + hardening headers on every response.
#   - Csrf (#198) rejects cross-origin browser writes to /api/* (default on).
#   - ApiKey (#198) gates /api/* when SUBARR_API_KEY is set (no-op otherwise).
#   - BasicAuth is outermost so a 401 challenge returns before any body
#     is built or compressed. No-op when SUBARR_USER/SUBARR_PASS unset.
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402
import secrets as _secrets  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

from .security_headers import SecurityHeadersMiddleware  # noqa: E402
from .auth import AuthGateMiddleware, session_cookie_name as _session_cookie_name  # noqa: E402
from .api_security import CsrfOriginMiddleware  # noqa: E402
from .request_crash_capture import RequestCrashCaptureMiddleware  # noqa: E402

# #238: signed session-cookie secret. Priority: SUBARR_SESSION_SECRET env →
# the secret PERSISTED in the DB (auth_secret table) → an ephemeral per-boot
# value. The DB-persisted secret means logins survive restarts AND uvicorn
# --reload with no env required (the ephemeral fallback was silently logging
# everyone out on every restart/reload). The DB read is best-effort + guarded;
# if the data dir isn't reachable at import we fall back to ephemeral.
from .auth_store import load_or_create_session_secret as _load_secret  # noqa: E402

_session_secret = settings.session_secret or _load_secret(settings.db_path)
if not _session_secret:
    _session_secret = _secrets.token_urlsafe(48)
    log.warning(
        "session secret is EPHEMERAL (no SUBARR_SESSION_SECRET and the DB-persisted "
        "secret was unavailable) — logins reset on restart. This should be rare; set "
        "SUBARR_SESSION_SECRET to a long random string if it persists."
    )

# #199: innermost — sees only exceptions that escaped route handlers (500s),
# records the sanitized (type, module:line) into CrashStore, re-raises. The
# recorder resolves app.state lazily because the store is built in lifespan,
# after this module-level registration.
app.add_middleware(
    RequestCrashCaptureMiddleware,
    crash_recorder=lambda exc: getattr(app.state, "crashes", None) and app.state.crashes.record(exc),
)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(CsrfOriginMiddleware, enabled=settings.csrf_protection)
# #238: forced-auth gate. Replaces the optional BasicAuth + ApiKey middlewares —
# the gate accepts session OR env-basic OR api-key as principals (current_principal).
# SessionMiddleware is registered LAST so it is OUTERMOST: it populates
# scope["session"] before the gate reads it.
app.add_middleware(
    AuthGateMiddleware,
    settings=settings,
    get_store=lambda: getattr(app.state, "auth_store", None),
)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret,
    # #411: instance-distinct cookie name (derived from the secret) so two subarr
    # copies on the same host don't clobber each other's login cookie.
    session_cookie=_session_cookie_name(_session_secret),
    same_site=settings.cookie_samesite,
    https_only=(settings.cookie_samesite == "none"),
    max_age=14 * 24 * 3600,
)

app.include_router(r_auth.router)
app.include_router(r_api_keys.router)
app.include_router(browse.router)
app.include_router(mode.router)
app.include_router(queue.router)
app.include_router(scan.router)
app.include_router(gpu.router)
app.include_router(logs.router)
app.include_router(admin.router)
app.include_router(integrations.router)
app.include_router(r_instances.router)
app.include_router(r_libraries.router)
app.include_router(coverage.router)
app.include_router(coverage_actions.router)
app.include_router(r_languages.router)
app.include_router(r_provenance.router)
app.include_router(r_schedule.router)
app.include_router(r_enrichment.router)
app.include_router(r_probe.router)
app.include_router(r_arr_mediainfo.router)
app.include_router(r_arbiter.router)
app.include_router(r_audio_lang.router)
app.include_router(r_providers.router)
app.include_router(r_blacklist.router)
app.include_router(r_household.router)
app.include_router(r_vision.router)
app.include_router(bazarr_sync.router)
app.include_router(r_updates.router)
app.include_router(r_discovery.router)
app.include_router(r_telemetry.router)
app.include_router(r_home.router)
app.include_router(r_onboarding.router)
app.include_router(r_sidecar.router)
app.include_router(r_vad.router)
app.include_router(r_arena.router)
app.include_router(r_audio_audit.router)
app.include_router(r_forced_segment.router)
app.include_router(r_per_file_task.router)
app.include_router(r_aftercare.router)
app.include_router(r_subgen_setup.router)
app.include_router(r_subgen_workers.router)


@app.get("/api/health")
def health() -> dict:
    # This is the ONE endpoint reachable before auth (allowlisted in auth.py).
    # Keep it to a liveness signal — don't leak config (media_root / subgen_url)
    # to an unauthenticated caller. Configured paths/URLs are available behind
    # auth via the integrations + settings endpoints.
    return {"status": "ok", "version": __version__}


@app.get("/api/health/tasks")
def health_tasks() -> dict:
    """#157: per-loop background-task health. Powers the header pill (any
    unhealthy) + the Health page (per-task status, last error, traceback).
    #234: each task carries `can_run_now` so the page shows a Run-now button
    on the loops that support an on-demand trigger.
    #666: each task also carries `paused`, the reason its loop is held off, or None."""
    from .job_pause import paused_states
    from .jobs import can_run_now

    th = getattr(app.state, "task_health", None)
    states = th.states() if th is not None else []
    paused = paused_states(getattr(app.state, "schedule", None))
    return {
        "tasks": [
            {
                **t.to_dict(),
                "can_run_now": can_run_now(t.task_name),
                "paused": paused.get(t.task_name),
            }
            for t in states
        ],
        "any_unhealthy": any(t.is_unhealthy for t in states),
        "unhealthy_count": sum(1 for t in states if t.is_unhealthy),
        "subgen_worker_warnings": r_subgen_workers.worker_warnings(app.state),
        "version": __version__,  # for the "Report a problem" prefill
    }


@app.post("/api/health/tasks/{task_name}/run")
async def run_health_task(task_name: str) -> dict:
    """#234: trigger a background loop on demand. 400 if the job isn't
    runnable; 409 if its component isn't available yet (early boot)."""
    from fastapi import HTTPException

    from .jobs import can_run_now, run_job

    if not can_run_now(task_name):
        raise HTTPException(400, detail=f"job {task_name!r} does not support run-now")
    if not await run_job(app.state, task_name):
        # run_job returns False for two different situations and cannot
        # distinguish them in a bool: the component is not on app.state yet
        # (early boot) or the trigger ran and threw. Naming only the first
        # would send a user to wait when they should be checking why their
        # Bazarr refused the connection, so say both.
        raise HTTPException(
            409,
            detail=(
                f"job {task_name!r} did not run: it is not ready yet, or it failed. "
                "Check the recent log for the reason."
            ),
        )
    return {"ran": True, "task_name": task_name}


_STATIC_DIR = Path(__file__).parent / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", RevalidatingStaticFiles(directory=_STATIC_DIR), name="static")

    # Browsers request /favicon.ico unconditionally (#138). Serve the
    # existing 32px PNG; the .ico extension in the URL is just convention.
    # 1-week revalidated cache to match the other version-stable favicons.
    _FAVICON_PNG = _STATIC_DIR / "v1" / "favicon-32.png"
    if _FAVICON_PNG.is_file():

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon() -> FileResponse:
            return FileResponse(
                _FAVICON_PNG,
                media_type="image/png",
                headers={"Cache-Control": "max-age=604800, must-revalidate"},
            )

    from fastapi.responses import RedirectResponse
    from fastapi import Request

    # v1.0 screens — high-fidelity React mockups from Claude Design.
    # All live under /static/v1/ so embedded relative paths
    # (home-hifi/tokens.css, home-hifi/atoms.jsx, etc.) resolve via the
    # existing StaticFiles mount. Each route below is a tidy URL that
    # redirects to the underlying .html so cross-screen <a href="/coverage">
    # navigation in the React chrome resolves naturally.
    _V1_DIR = _STATIC_DIR / "v1"
    if _V1_DIR.is_dir():
        # Screen → static-file map. Add a route per screen as design ships.
        # The pretty URL is the source of truth for cross-screen links in
        # chrome.jsx; the underlying .html file is an implementation detail.
        _V1_SCREENS = {
            "/login": "auth.html",  # #238: forced-auth setup/login (gate-bypassed)
            "/setup": "auth.html",
            "/home": "home.html",
            "/coverage": "coverage.html",
            "/onboarding": "onboarding.html",
            "/rules": "rules.html",
            "/settings": "settings.html",
            "/file-modal": "file-modal.html",
            "/queue": "queue.html",
            "/library": "library.html",
            "/logs": "logs.html",
            "/review": "review.html",  # v1.1.1: dedicated audio-lang review queue
            "/arena": "arena.html",  # #131: tuning-lab config sweep
            "/health": "health.html",  # #157: background-task health
            "/aftercare": "aftercare.html",  # #156: job aftercare review
        }

        def _make_v1_route(html_file: str):
            # #165: forward the query string — deep-links like /arena?path=…
            # must survive the redirect or the page mounts with an empty
            # window.location.search and the pre-seed silently no-ops.
            def _v1_screen(request: Request):
                q = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(url=f"/static/v1/{html_file}{q}", status_code=302)

            return _v1_screen

        for _path, _html in _V1_SCREENS.items():
            if (_V1_DIR / _html).is_file():
                app.add_api_route(_path, _make_v1_route(_html), methods=["GET"])

    # Root route — smart redirect based on onboarding state. First-time users
    # hit the wizard, configured installs land on Home. Legacy vanilla-JS UI
    # was retired in v1.0 (#118).
    @app.get("/")
    def index(request: Request):
        store = getattr(request.app.state, "onboarding", None)
        if store is not None:
            try:
                state = store.get()
                # #262: only force the wizard on a genuine first run. An install
                # configured via env vars never completes the wizard, so gating
                # on is_complete alone dragged established users into a blank
                # wizard after login. Explicit "Re-run setup" links straight to
                # /onboarding and so is unaffected by this gate.
                if not state.is_complete and not install_is_configured(settings):
                    return RedirectResponse(url="/onboarding", status_code=302)
            except Exception as e:
                log.warning("onboarding state lookup failed at /: %r", e)
        return RedirectResponse(url="/home", status_code=302)
else:
    # Packaging regression — static assets weren't installed alongside the
    # package. Log loudly + return a useful 503 at / so the failure mode is
    # visible. See pyproject.toml [tool.setuptools.package-data] for the
    # canonical fix.
    log.error(
        "subarr static directory not found at %s — frontend will 404. "
        "Check pyproject.toml [tool.setuptools.package-data] subarr = ['static/**/*'].",
        _STATIC_DIR,
    )

    @app.get("/")
    def index_missing() -> dict:
        from fastapi import HTTPException

        raise HTTPException(503, detail=f"frontend not packaged — expected static dir at {_STATIC_DIR}")


def main() -> None:
    import uvicorn

    log.info("subarr %s on port %d", __version__, settings.port)
    uvicorn.run("subarr.app:app", host="0.0.0.0", port=settings.port, reload=False)  # nosec B104 — container deployment must bind 0.0.0.0 to be reachable from sibling containers


if __name__ == "__main__":
    main()
