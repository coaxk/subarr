"""Coverage reconciliation engine.

Given Bazarr's "wanted" list, enrich each row with:
- Sonarr/Radarr metadata (originalLanguage, monitored, tags, path)
- Filesystem reality (does any .*.srt already exist next to the file? if so,
  Bazarr's view is stale; flag for scan-disk)
- Tautulli watch-history score (recency + grandparent rewatch signal)

Output is a flat list of CoverageItem dicts. The frontend renders + filters.

Sequential per-source then merge — never blocks on one slow integration
unless every upstream is slow. Each upstream is wrapped in try/except so
a single failure degrades gracefully (the engine returns whatever it
managed to assemble; the response includes a `sources` field showing
which integrations contributed).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .config import settings
from .paths import (
    UNSUPPORTED_EXTS,
    VIDEO_EXTS,
    canonical_to_fs,
    image_sidecar_names,
    library_for_canonical,
    library_label,
    strip_arr_prefix,
)
from .integrations import IntegrationError
from .integrations.bazarr import BazarrClient
from .integrations.radarr import RadarrClient
from .integrations.sonarr import SonarrClient
from .integrations.tautulli import TautulliClient

log = logging.getLogger(__name__)


@dataclass
class CoverageItem:
    media_type: str  # "episode" | "movie"
    title: str  # series title (episodes) / movie title
    episode_title: str | None = None
    episode_number: str | None = None  # "1x03"
    original_language: str | None = None
    monitored: bool | None = None
    tags: list[str] = field(default_factory=list)
    # Filesystem reality
    canonical_path: str | None = None  # relative to media_root, parent dir of the video
    has_sub_on_disk: bool = False  # any *.srt next to the video
    sub_files_seen: list[str] = field(default_factory=list)
    # [#594] COMPLETE external image-subtitle pairs (.idx + .sub) beside the
    # video, by .idx filename. Deliberately NOT folded into has_sub_on_disk:
    # that means a TEXT sub and drives both "stale: disk already has .srt" and
    # a Bazarr rescan suggestion, neither of which is true of a bitmap pair.
    # Also not folded into embedded_en, which describes tracks INSIDE the
    # container -- rendering an external file as "embedded" sends the reader
    # hunting for a track that is not there.
    image_subs_on_disk: list[str] = field(default_factory=list)
    # #671: plain <stem>.srt sidecars (no language token), set only by _add_radarr_blind_movie_rows.
    sidecar_no_lang: list[str] = field(default_factory=list)
    # #684: Bazarr recorded the plain sidecar as English (same folder, same size).
    via_bazarr: bool = False
    # #684: Bazarr's language for a plain sidecar it recorded as NOT English.
    sidecar_bazarr_lang: dict | None = None
    # Bazarr cross-reference
    bazarr_sonarr_id: int | None = None
    bazarr_radarr_id: int | None = None
    bazarr_episode_id: int | None = None
    # #671: True only for rows built from Bazarr's wanted lists — radarr_id
    # alone cannot tell them from _add_radarr_blind_movie_rows.
    bazarr_wanted: bool = False
    missing_subtitles: list[str] = field(default_factory=list)
    # ffprobe-driven embedded reconciliation (v1.1 batch 1 hotfix)
    embedded_en: str | None = None  # 'EN' / 'EN(forced)' / 'EN(SDH)' / 'EN(commentary)' / 'EN(image)' / None
    audio_langs: list[str] = field(default_factory=list)
    # [#633] The probe's raw audio tracks, (ffprobe language tag, default flag)
    # in stream order. audio_langs is rewritten later by user/Plex/Whisper hints;
    # this is what subgen itself will read, so the per-file task gate uses it.
    # Internal: never serialized (to_dict builds its payload field by field).
    audio_tracks: list[tuple[str | None, bool]] = field(default_factory=list)
    audio_lang_codes: list[str] | None = None  # #357: multilingual set (>=2 langs)
    suggest_bazarr_rescan: bool = False
    # Resolved file path (file-level, not series-dir; populated when
    # Sonarr's episode_file is fetched during enrichment)
    file_canonical_path: str | None = None
    # v1.1-B: Sonarr/Radarr's authoritative "we don't have a file yet"
    # signal. When True, Bazarr is asking for subs on a file that hasn't
    # been imported — not actionable, suppress from default queue view.
    pending_download: bool = False
    # v1.1-E: Tautulli reports a Plex session streaming this title now.
    now_playing: bool = False
    # v1.1-I: Sonarr/Radarr imported the file in the last 24h.
    just_imported: bool = False
    # #117: epoch seconds when Sonarr/Radarr imported this file (from
    # /history?eventType=3). Drives the settle-window — the frontend computes
    # "settling (Xm left)" from this + the rules' settle_minutes, always live
    # (no stale cached countdown). None when unknown / outside the lookback.
    import_ts: float | None = None
    # #140: set on EVERY episode of a series whose episodes resolve (high-trust
    # user/whisper detection) to ≥2 distinct NON-English spoken languages — the
    # signature of two different shows merged into one Sonarr series (wrong
    # downloads). `series_mixed_langs` is the sorted set of foreign langs found,
    # for the "why" breakdown. False for the common, legitimate cases (single
    # foreign language, or foreign + English dub).
    series_mixed_languages: bool = False
    series_mixed_langs: list[str] = field(default_factory=list)
    # v1.1-H: Sonarr calendar says this airs in the next 48h.
    airing_soon: bool = False
    # v1.1-O: audio language data-quality flags.
    # `audio_label_suspect` = ffprobe says English audio but show is foreign
    #   per Sonarr/Radarr originalLanguage (the encoder probably defaulted
    #   to "eng" without setting the real language).
    # `audio_label_unknown` = ffprobe found no language tag at all ("und")
    #   AND we have no other evidence — needs review or Whisper detection.
    # `audio_label_notes` = human-readable evidence trail for the UI tooltip
    #   ("track 0: tag='eng' but title says 'fre'" / "originalLanguage=Spanish
    #   but audio_langs=['eng']" / etc).
    audio_label_suspect: bool = False
    audio_label_unknown: bool = False
    audio_label_notes: list[str] = field(default_factory=list)
    # v1.1.1 #219: synthetic row generated by the Bazarr-blind defense
    # because Bazarr's wanted view structurally excludes this file (foreign-
    # language series with file metadata claiming English audio). Frontend
    # uses this to render a distinct reason chip ("audio-mislabel-suspect")
    # and surface the upstream fix (set series Language Profile in Sonarr).
    bazarr_blind: bool = False
    # v1.1.1 #219 closer: True once the user verified the audio language
    # for this file. The classifier sets this when the user_verifications
    # lookup hits. Combined with bazarr_blind, the frontend renders a
    # distinct "awaiting Bazarr sync" reason (we propagated to Sonarr but
    # Bazarr's next sync hasn't fired yet) instead of the stale "mislabeled"
    # label that no longer reflects reality.
    audio_verified: bool = False
    # How the audio language was determined, for the UI confidence badge:
    #   "user"    — you verified it (highest trust)
    #   "whisper" — Whisper multi-chunk robust detect
    #   "plex"    — your Plex / Tautulli audio-track pick
    #   "ffprobe" — the file's metadata tag only (lowest trust — wrong on retags)
    #   None      — no confident source (suspect / unknown / no audio)
    audio_source: str | None = None
    # #90: Whisper heard a different language than the file's tag/metadata claimed
    # (e.g. tagged 'rus' but the audio is Korean). Frontend surfaces a
    # "tag → audio (verified)" badge so the mislabel is visible.
    audio_label_whisper_mismatch: bool = False
    # Scoring
    score: int = 0
    score_reasons: list[str] = field(default_factory=list)
    # Probe-gate: has subarr actually analyzed this file?
    #   verified     — a probe matched this row (audio/embedded data resolved)
    #   probe_failed — the file is in probe_failures (couldn't analyze)
    #   unprobed     — no probe + no failure yet (not analyzed)
    #   unsupported  — the resolved file is a disc image / non-video container
    #                  (e.g. a multi-episode .iso) that can't be per-episode
    #                  probed or transcribed — disqualified, not "Analyzing".
    # Only `verified` rows are presented as confident, actionable gaps; the
    # rest are bucketed and held until the probe runs.
    verification_state: str = "unprobed"
    # #79: this file's only English embedded sub is a *forced* track AND the
    # connected subgen has IGNORE_FORCED_SUBTITLES OFF — meaning subgen will
    # SKIP it rather than transcribe a full English sub. Gated on the runtime
    # capability subgen reports via GET /queue (capabilities.ignore_forced_-
    # subtitles). When True this row is a DISTINCT non-actionable state — NOT
    # a normal fillable gap — so the UI can explain "subgen will skip (forced-
    # only); enable IGNORE_FORCED_SUBTITLES" instead of dangling an un-fillable
    # gap. When the cap is on, this stays False and the forced-only row is a
    # normal partial-coverage gap.
    forced_only_subgen_will_skip: bool = False
    # [#458] English exists but ONLY as an image track (PGS/VobSub) AND the
    # connected subgen will not transcribe it. Same shape as the field above:
    # a distinct non-actionable state, not a hidden row.
    image_only_subgen_will_skip: bool = False
    # [#505] The wanted language is one THIS subgen cannot produce at all.
    # Whisper writes one language per job: translate always emits English,
    # transcribe emits the file's own audio language. A row wanting Spanish
    # from a translate-mode instance is unsatisfiable no matter how often it
    # is queued, and queueing it anyway is an infinite refuse-requeue loop.
    wanted_lang_subgen_cannot_produce: bool = False
    # #159: the default/first audio track isn't the show's original language but
    # a track that IS exists — transcribing the default double-translates a dub
    # (e.g. Russian show, German dub default, original Russian on track 2). The
    # Review flow offers a one-click mkvpropedit default-track swap. Only set for
    # .mkv files where a swap target exists; cleared for user-dismissed files.
    default_track_mismatch: bool = False
    mismatch_default_track_lang: str | None = None  # current default track lang (ISO-639-1)
    mismatch_native_track_lang: str | None = None  # the original language (ISO-639-1)
    mismatch_native_audio_ordinal: int | None = None  # 1-based audio ordinal for the swap

    def _library_label(self) -> dict[str, str]:
        """#161 Phase 2: resolve this row's library from its canonical (fail-soft
        to library 0). Delegates to the shared paths.library_label (#378)."""
        return library_label(self.file_canonical_path or self.canonical_path or "")

    def to_dict(self) -> dict[str, Any]:
        from .langs import normalize_lang

        return {
            "media_type": self.media_type,
            "title": self.title,
            "episode_title": self.episode_title,
            "episode_number": self.episode_number,
            "original_language": self.original_language,
            "monitored": self.monitored,
            "tags": self.tags,
            "canonical_path": self.canonical_path,
            "has_sub_on_disk": self.has_sub_on_disk,
            "sub_files_seen": self.sub_files_seen,
            "bazarr": {
                "sonarr_id": self.bazarr_sonarr_id,
                "radarr_id": self.bazarr_radarr_id,
                "episode_id": self.bazarr_episode_id,
                "missing_subtitles": list(self.missing_subtitles) if self.bazarr_wanted else [],
            },
            "bazarr_wanted": self.bazarr_wanted,
            # #683: the languages subarr treats the row as needing; Bazarr's own list is under "bazarr" only when bazarr_wanted.
            "wanted_langs": list(self.missing_subtitles),
            "embedded_en": self.embedded_en,
            # #358: emit 2-letter ISO-639-1 so the frontend picker (2-letter
            # options) pre-selects the detected audio; internal item.audio_langs
            # stays the raw ffprobe tag for the suspect/cross-check logic.
            "audio_langs": [normalize_lang(l) or l for l in self.audio_langs],
            "audio_lang_codes": self.audio_lang_codes,  # #357
            "suggest_bazarr_rescan": self.suggest_bazarr_rescan,
            "file_canonical_path": self.file_canonical_path,
            # #161 Phase 2: provenance label so every UI surface can show/filter
            # by library (instance name derivable downstream from the binding).
            "library": self._library_label(),
            "pending_download": self.pending_download,
            "now_playing": self.now_playing,
            "just_imported": self.just_imported,
            "import_ts": self.import_ts,
            "series_mixed_languages": self.series_mixed_languages,
            "series_mixed_langs": self.series_mixed_langs,
            "airing_soon": self.airing_soon,
            "audio_label_suspect": self.audio_label_suspect,
            "audio_label_unknown": self.audio_label_unknown,
            "audio_label_notes": self.audio_label_notes,
            "bazarr_blind": self.bazarr_blind,
            "audio_verified": self.audio_verified,
            "audio_source": self.audio_source,
            "audio_label_whisper_mismatch": self.audio_label_whisper_mismatch,
            "score": self.score,
            "score_reasons": self.score_reasons,
            "verification_state": self.verification_state,
            "forced_only_subgen_will_skip": self.forced_only_subgen_will_skip,
            "image_only_subgen_will_skip": self.image_only_subgen_will_skip,
            "image_subs_on_disk": self.image_subs_on_disk,
            "sidecar_no_lang": self.sidecar_no_lang,
            "via_bazarr": self.via_bazarr,
            "sidecar_bazarr_lang": self.sidecar_bazarr_lang,
            "wanted_lang_subgen_cannot_produce": self.wanted_lang_subgen_cannot_produce,
            "default_track_mismatch": self.default_track_mismatch,
            "mismatch_default_track_lang": self.mismatch_default_track_lang,
            "mismatch_native_track_lang": self.mismatch_native_track_lang,
            "mismatch_native_audio_ordinal": self.mismatch_native_audio_ordinal,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CoverageItem:
        """Rebuild an item from a to_dict() snapshot row (#685)."""
        from dataclasses import fields

        names = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in d.items() if k in names}
        b = d.get("bazarr")
        if isinstance(b, dict):
            for key, field_name in (
                ("sonarr_id", "bazarr_sonarr_id"),
                ("radarr_id", "bazarr_radarr_id"),
                ("episode_id", "bazarr_episode_id"),
            ):
                if field_name not in kwargs and key in b:
                    kwargs[field_name] = b[key]
        if "missing_subtitles" not in kwargs:
            if isinstance(d.get("wanted_langs"), list):
                kwargs["missing_subtitles"] = list(d["wanted_langs"])
            elif isinstance(b, dict) and isinstance(b.get("missing_subtitles"), list):
                kwargs["missing_subtitles"] = list(b["missing_subtitles"])
        return cls(**kwargs)


@dataclass
class CoverageReport:
    generated_at: float
    sources: dict[str, dict[str, Any]]  # name -> {ok: bool, count?: int, error?: str}
    items: list[CoverageItem]

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "sources": self.sources,
            "items": [i.to_dict() for i in self.items],
            "totals": {
                "items": len(self.items),
                "episodes": sum(1 for i in self.items if i.media_type == "episode"),
                "movies": sum(1 for i in self.items if i.media_type == "movie"),
                "with_disk_sub": sum(1 for i in self.items if i.has_sub_on_disk),
                "embedded_full_en": sum(1 for i in self.items if i.embedded_en == "EN"),
                "suggest_bazarr_rescan": sum(1 for i in self.items if i.suggest_bazarr_rescan),
                # v1.1-B
                "pending_download": sum(1 for i in self.items if i.pending_download),
                "actionable": sum(1 for i in self.items if not i.pending_download),
            },
        }


class IntegrationBundle:
    """Holds the integration clients + close-all helper. App lifespan owns one
    instance. #161: the arr/bazarr trio is keyed per instance id; tautulli/plex
    stay singleton. ``bundle.sonarr/.radarr/.bazarr`` alias instance 0 so the
    many existing read sites keep working unchanged."""

    _ARR_SERVICES = ("sonarr", "radarr", "bazarr")

    def __init__(self):
        # SonarrClient/RadarrClient/BazarrClient are already imported at module
        # scope — reuse them, do not re-import locally.
        ctors = {"sonarr": SonarrClient, "radarr": RadarrClient, "bazarr": BazarrClient}
        self._clients: dict[str, dict[str, object]] = {svc: {} for svc in self._ARR_SERVICES}
        for inst in settings.instances:
            if inst.service not in self._clients:
                continue
            self._clients[inst.service][inst.id] = ctors[inst.service](
                base_url=inst.url, api_key=inst.api_key
            )
        # Defensive: guarantee an instance 0 per service even if settings.instances
        # was never rebuilt (keeps the alias properties total). Guard with ``in``
        # (NOT setdefault) — setdefault would eagerly construct a throwaway client
        # every call, leaking an unclosed httpx.AsyncClient.
        for svc in self._ARR_SERVICES:
            if "" not in self._clients[svc]:
                self._clients[svc][""] = ctors[svc]()

        self.tautulli = TautulliClient()
        # v1.1.1: Plex client for partial-scan-on-sidecar-write. Constructed
        # with env-driven config; .is_configured() reflects whether url+token
        # are present so callers degrade gracefully if Plex isn't set up.
        from .integrations.plex import PlexClient

        self.plex = PlexClient(
            base_url=settings.plex_url,
            token=settings.plex_token,
            default_section=settings.plex_section,
            path_prefix=settings.plex_path_prefix,
            media_root=str(settings.media_root),
        )

        # #71 Slice 2a: Jellyfin sibling to Plex. Constructed unconditionally
        # (mirrors Plex); .is_configured() reflects whether JELLYFIN_* is set
        # so callers degrade gracefully if Jellyfin isn't in use.
        from .integrations.jellyfin import JellyfinClient

        self.jellyfin = JellyfinClient(
            base_url=settings.jellyfin_url,
            api_key=settings.jellyfin_api_key,
            path_prefix=settings.jellyfin_path_prefix,
            media_root=str(settings.media_root),
        )

    def client_for(self, service: str, instance_id: str | None):
        """Resolve a client by (service, instance id). Empty/unknown id falls
        back to instance 0 — the single-stack invariant."""
        pool = self._clients[service]
        return pool.get(instance_id or "") or pool[""]

    # Read/write aliases for instance 0. Reads resolve the env-backed default
    # client; writes swap it (preserves the long-standing test idiom + any
    # runtime that replaces a single client). Multi-instance code uses
    # client_for()/clients_for() instead.
    @property
    def sonarr(self):
        return self._clients["sonarr"][""]

    @sonarr.setter
    def sonarr(self, client):
        self._clients["sonarr"][""] = client

    @property
    def radarr(self):
        return self._clients["radarr"][""]

    @radarr.setter
    def radarr(self, client):
        self._clients["radarr"][""] = client

    @property
    def bazarr(self):
        return self._clients["bazarr"][""]

    @bazarr.setter
    def bazarr(self, client):
        self._clients["bazarr"][""] = client

    @property
    def media_servers(self) -> list:
        """All constructed media-server clients (Plex + Jellyfin). Callers
        fan out over this and filter on is_configured()."""
        return [self.plex, self.jellyfin]

    async def aclose(self) -> None:
        closers = [c.aclose() for pool in self._clients.values() for c in pool.values()]
        closers.append(self.tautulli.aclose())
        closers.append(self.plex.aclose())
        closers.append(self.jellyfin.aclose())
        await asyncio.gather(*closers, return_exceptions=True)


class ResolvedClients(NamedTuple):
    sonarr: object
    radarr: object
    bazarr: object


def clients_for(bundle: "IntegrationBundle", canonical: str) -> ResolvedClients:
    """Resolve the (sonarr, radarr, bazarr) clients that own a row's library.
    The row's '@slug' head -> Library -> bound instance ids -> clients. Empty
    bindings resolve to instance 0, so single-stack is byte-identical. The
    caller picks sonarr vs radarr by content type (#161 Phase 2+ wiring)."""
    lib = library_for_canonical(canonical)
    return ResolvedClients(
        sonarr=bundle.client_for("sonarr", lib.sonarr_id),
        radarr=bundle.client_for("radarr", lib.radarr_id),
        bazarr=bundle.client_for("bazarr", lib.bazarr_id),
    )


# ───────────────────────────── helpers ──────────────────────────────────────


def _scan_for_srt(canonical_dir: str) -> tuple[bool, list[str]]:
    """Shallow check: does any *.srt exist directly under <media_root>/<canonical>?
    Returns (has_any, list_of_filenames). Best-effort; errors swallowed.

    Kept for the movie path (Radarr's path IS the movie folder, with the
    video + sibling .srt at the same level). For episodes use
    `_scan_for_srt_recursive` + `_match_episode_srt_pattern` because the
    series dir contains Season N/ subfolders the .srt actually lives in.
    """
    if not canonical_dir:
        return False, []
    try:
        # #134: library-aware resolve (@slug/ heads). PathOutsideRootError is
        # a ValueError subclass, so unknown libraries fall into the existing
        # benign-empty handling below.
        full = canonical_to_fs(canonical_dir)
        if not full.is_dir():
            return False, []
        srts = sorted(p.name for p in full.iterdir() if p.is_file() and p.suffix.lower() == ".srt")
        return bool(srts), srts
    except (OSError, ValueError):
        return False, []


def _scan_for_image_pairs(canonical_dir: str) -> list[str]:
    """[#594] COMPLETE external image-subtitle pairs directly under
    <media_root>/<canonical_dir>, by .idx filename. Movie-path counterpart of
    `_scan_for_srt` (Radarr's path IS the movie folder).

    Delegates to `image_sidecar_names` with an empty stem, which matches every
    entry, so pair-completeness and case-insensitive extensions are decided in
    exactly one place rather than reimplemented per call site.
    """
    if not canonical_dir:
        return []
    try:
        full = canonical_to_fs(canonical_dir)
        if not full.is_dir():
            return []
        return image_sidecar_names(full, "")
    except (OSError, ValueError):
        return []


def _scan_sidecars_recursive(canonical_dir: str) -> tuple[list[str], list[str]]:
    """[#594] ONE walk, both sidecar kinds: `(srt_paths, image_idx_paths)`.

    Deliberately a single traversal. #104 established that the per-series
    recursive walk is the DOMINANT cost of a coverage build — ~668 series
    walked serially blocked it for minutes — so adding a second walk for
    `.idx` would have doubled the thing that was already the bottleneck.

    `os.walk` rather than `rglob` + `is_file()`: os.walk already separates
    files from directories, so it needs no per-entry stat. Here `/mnt/c` is 9p
    and the library is CIFS, where the stat IS the expensive operation, so this
    is cheaper than the single-extension rglob it replaces rather than merely
    equal. Relative paths are built as strings, so they match the old
    `relative_to` output exactly and the per-episode matchers are unaffected.

    An image pair is returned only when its `.sub` partner is in the SAME
    directory, decided from that directory's own listing.
    """
    if not canonical_dir:
        return [], []
    try:
        # #134: library-aware resolve — see _scan_for_srt.
        full = canonical_to_fs(canonical_dir)
        if not full.is_dir():
            return [], []
        srts: list[str] = []
        images: list[str] = []
        for dirpath, _dirnames, filenames in os.walk(full):
            lows = {f.lower() for f in filenames}
            for f in filenames:
                low = f.lower()
                if low.endswith(".srt"):
                    srts.append(str(Path(dirpath, f).relative_to(full)))
                elif low.endswith(".idx") and (low[:-4] + ".sub") in lows:
                    images.append(str(Path(dirpath, f).relative_to(full)))
        return sorted(srts), sorted(images)
    except (OSError, ValueError):
        return [], []


def _scan_for_srt_recursive(canonical_dir: str) -> list[str]:
    """Every .srt under <media_root>/<canonical_dir>, as relative paths.

    Contract unchanged; now a view over `_scan_sidecars_recursive` so the walk
    happens once per series no matter how many sidecar kinds we care about.
    """
    return _scan_sidecars_recursive(canonical_dir)[0]


# #104: the per-series rglob is the dominant cost of a coverage build —
# ~668 foreign series each walked one-at-a-time blocked the build for
# minutes. We now fan the rglobs out across a bounded thread pool. The
# cap matters: an UNBOUNDED fan-out would have hundreds of concurrent
# rglobs hammering the NAS at once, which chokes it worse than serial.
# 8-wide is a sane default (matches typical NAS spindle/SMB concurrency
# without thrashing); tune via the call site if needed.
_SRT_SCAN_CONCURRENCY = 8


async def _build_sidecar_index_parallel(
    canonical_dirs,
    cap: int = _SRT_SCAN_CONCURRENCY,
) -> dict[str, list[str]]:
    """Recursively scan each (unique, non-empty) series canonical dir for
    .srt files, with bounded concurrency. Returns {canonical_dir: [rel
    srt paths]}. Each dir is scanned exactly once (deduped here), so the
    build's two pass-loops can read straight from the result dict instead
    of awaiting an rglob inline.

    Concurrency is capped via a semaphore so we parallelise the I/O wait
    without unbounded fan-out onto the NAS. Each individual scan still
    runs in a worker thread (rglob is blocking) so the event loop stays
    free."""
    unique = [d for d in dict.fromkeys(canonical_dirs) if d]
    if not unique:
        return {}
    sem = asyncio.Semaphore(max(1, cap))

    async def _one(d: str) -> tuple[str, tuple[list[str], list[str]]]:
        async with sem:
            paths = await asyncio.to_thread(_scan_sidecars_recursive, d)
        return d, paths

    pairs = await asyncio.gather(*[_one(d) for d in unique])
    return dict(pairs)


def _match_episode_srt_pattern(srt_paths: list[str], episode_number: str | None) -> tuple[bool, list[str]]:
    """Given a list of relative .srt paths under a series dir and an
    episode_number ('1x3'), return (any_match, matching_paths).
    Match is case-insensitive S<NN>E<NN> substring in the srt filename.

    FALLBACK PATTERN ONLY — used when Sonarr's authoritative episodeFile.path
    isn't available. Misses release-team naming conventions like 'Part.N',
    'Ep01', 'Episode_3', etc. Prefer `_sidecars_for_file` when the file path
    is known."""
    if not episode_number or "x" not in episode_number or not srt_paths:
        return False, []
    try:
        season, ep = episode_number.split("x")
        pat = f"s{int(season):02d}e{int(ep):02d}"
    except (ValueError, TypeError):
        return False, []
    matches = [p for p in srt_paths if pat in p.lower()]
    return bool(matches), matches


def _sidecars_for_file(srt_paths: list[str], file_canonical: str) -> list[str]:
    """Authoritative sidecar finder: given the actual video file's canonical
    path (e.g. 'TV/Stanley H/Season 1/Stanley.H.Part.1.SUBBED.720p.WEB.h264-WEBTUBE.mkv')
    return every .srt that shares the basename stem.

    Catches Part.N / Episode_NN / 1x1 / arbitrary release naming because we
    match against the actual filename Sonarr says is on disk — no guessing."""
    if not file_canonical or not srt_paths:
        return []
    name = file_canonical.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0].lower()  # strip extension
    return [
        p
        for p in srt_paths
        if p.rsplit("/", 1)[-1].lower().startswith(stem + ".")
        or p.rsplit("/", 1)[-1].lower() == stem + ".srt"
    ]


# Release-team and tool tokens that look like 2-3 char alpha but are not
# language codes. Heuristic list — extend as we hit new ones.
_KNOWN_TOOLS = {"alass", "autosubsync", "ffsubsync", "subsync"}
_KNOWN_NON_LANG = {
    "web",
    "hdtv",
    "dvd",
    "uhd",
    "hdr",
    "sdr",
    "ddp",
    "aac",
    "dts",
    "ac3",
    "flac",
    "x264",
    "x265",
    "ind",
    "rep",
    "tla",
    "ntb",
    "syn",
}
# Plex / Bazarr caption markers that follow a language code
# (`Movie.en.sdh.srt`, `Movie.es.cc.srt`). Not language codes.
_CAPTION_SUFFIXES = {"sdh", "cc"}
_SIDECAR_SKIP_TOKENS = _KNOWN_TOOLS | _KNOWN_NON_LANG | _CAPTION_SUFFIXES


def _is_known_language_token(tok: str) -> bool:
    """True when `tok` is a real language code, not just 2-3 letters."""
    from .langs import is_language_code

    return is_language_code(tok)


def _shaped_lang_token(tok: str) -> bool:
    return 2 <= len(tok) <= 3 and tok.isalpha()


def _trailing_suffix_cluster(tokens: list[str]) -> list[str]:
    """Suffix tokens at the end of a sidecar stem, nearest last.

    Stops at the first token that is not a tool, release tag, caption marker,
    or language-shaped token. `default` in `Movie.en.default.srt` ends the
    cluster before `en`.
    """
    cluster: list[str] = []
    for tok in reversed(tokens):
        if tok in _SIDECAR_SKIP_TOKENS or tok == "hi" or _shaped_lang_token(tok):
            cluster.append(tok)
            continue
        break
    return cluster


def _lang_in_cluster(cluster: list[str]) -> str | None:
    """Language in a trailing cluster, treating `hi` as a marker only there."""
    for i, tok in enumerate(cluster):
        if tok in _SIDECAR_SKIP_TOKENS or not _shaped_lang_token(tok):
            continue
        if tok == "hi":
            preceded = any(
                _shaped_lang_token(left)
                and left not in _SIDECAR_SKIP_TOKENS
                and left != "hi"
                and _is_known_language_token(left)
                for left in cluster[i + 1 :]
            )
            if preceded:
                continue
        return tok
    return None


def _lang_scanning_past_unknown(tokens: list[str]) -> str | None:
    """First language-shaped token from the end, walking past longer tokens.

    This is the pre-cluster scan. `sdh` and `cc` stay markers, so a name that
    is only a caption suffix is still undefined.
    """
    for tok in reversed(tokens):
        if not _shaped_lang_token(tok):
            continue
        if tok in _SIDECAR_SKIP_TOKENS:
            continue
        return tok
    return None


def _sidecar_lang_token(tokens: list[str]) -> str | None:
    """Language token in a sidecar stem.

    The trailing suffix cluster decides whether `hi` is a hearing-impaired
    marker or Hindi. `Mr. Title.hi.srt` stays Hindi (`hi`) even though `mr`
    is also the Marathi code, because `Title` is outside that cluster.

    A longer token after the language (`Movie.en.default.srt`,
    `Movie.zh-Hans.srt`, `Movie.en.WEBRip.srt`) is not part of the cluster.
    When the cluster has no language, fall back to scanning every token so
    that language is still found. `sdh` and `cc` are always caption markers.
    """
    cluster = _trailing_suffix_cluster(tokens)
    return _lang_in_cluster(cluster) or _lang_scanning_past_unknown(tokens)


def _lang_token_from_srt_name(name: str) -> str:
    """Language token for one sidecar filename, or 'und'.

    Does not apply the forced-sidecar exclusion. Callers that decide coverage
    (`_langs_in_sidecars`) drop `<stem>.<lang>.forced.srt` before this.
    """
    import re

    lower = name.rsplit("/", 1)[-1].lower()
    if lower.endswith(".srt"):
        lower = lower[:-4]
    return _sidecar_lang_token(re.split(r"[.\-]", lower)) or "und"


def _langs_in_sidecars(sidecars: list[str]) -> set[str]:
    """Parse 2-letter language codes from sidecar filenames.

    Convention: '<basename>.<lang>.srt' (e.g. '...WEBTUBE.en.srt' → 'en').
    Plain '<basename>.srt' → 'und' (undefined; could be anything).
    Tool-suffix forms ('....en.alass.srt', '....en.ffsubsync.srt') and caption
    suffixes ('....en.sdh.srt', '....es.hi.srt', '....en.cc.srt') resolve to
    the language, not the trailing marker."""
    import re

    # [2026-05-30] Split on BOTH dots AND hyphens. Release teams pack
    # the lang code into a hyphen-suffixed cluster ("…x264-iND-en.srt")
    # because they reuse a release-name template. The dot-only splitter
    # in v1.0 missed those because it saw the whole "x264-iND-en" as
    # one token (not alpha → skipped, fell through to "und"). Original
    # subarr handled both separators.

    # [#485] A FORCED sidecar is not full coverage. subarr already treats
    # embedded forced tracks this way (has_usable_embedded_english excludes
    # them, coverage reports EN(forced), #79 built forced_only_subgen_will_skip
    # around it) but sidecars never got the same rule, so `<stem>.en.forced.srt`
    # counted as English coverage.
    #
    # That is a closed loop rather than a theoretical gap: subarr's own #364
    # WRITES `.en.forced.srt`, and #475 made that the default naming. So subarr
    # produced a forced sidecar, counted it as coverage, and then refused to
    # queue the full transcription the user actually wanted.
    #
    # Same bug fixed on the subgen side in subarr-subgen v4.24, reported
    # upstream as McCloudS/subgen#358.
    from .forced_segment import _FORCED_TOKEN

    langs: set[str] = set()
    for p in sidecars:
        name = p.rsplit("/", 1)[-1].lower()
        if not name.endswith(".srt"):
            continue
        # Strip .srt, then split on dots AND hyphens to extract every
        # potential lang-shaped token regardless of separator style.
        tokens = re.split(r"[.\-]", name[:-4])
        # Checked against TOKENS, never as a substring: a real episode in the
        # test library is titled "Forced Labour", and a substring test would
        # silently stop counting its subtitles.
        if _FORCED_TOKEN in tokens:
            continue
        langs.add(_sidecar_lang_token(tokens) or "und")
    return langs


def _episode_file_canonical(
    sonarr_episode_id: int | None,
    ep_file_paths: dict[int, str],
    sonarr_eps_by_id: dict[int, dict],
) -> str | None:
    """Resolve a wanted episode's actual file to a canonical path via the
    prefetched Sonarr maps (sonarrEpisodeId → episodeFileId → episodeFile
    .path → strip ARR prefix). Returns None when Sonarr has no file for the
    episode (not yet downloaded) — callers must treat that as pending, not
    fabricate a path."""
    if sonarr_episode_id is None:
        return None
    ep = sonarr_eps_by_id.get(sonarr_episode_id) or {}
    ep_file_id = ep.get("episodeFileId")
    abs_path = ep_file_paths.get(ep_file_id) if ep_file_id else None
    if not abs_path:
        return None
    return strip_arr_prefix(abs_path) or abs_path


def _episode_image_pairs(
    *,
    sonarr_episode_id: int | None,
    ep_file_paths: dict[int, str],
    sonarr_eps_by_id: dict[int, dict],
    series_image_paths: list[str],
    episode_number: str | None,
) -> list[str]:
    """[#594] The complete .idx/.sub pairs belonging to ONE episode.

    Same two-tier resolution as `_stale_for_episode`: prefer Sonarr's
    authoritative episodeFile.path, which catches Part.N / Episode_NN /
    arbitrary release naming, and fall back to the S<NN>E<NN> substring only
    when no file path is known.

    Unlike the .srt case there is NO wanted-language gate. An image pair never
    satisfies a wanted language — it is context explaining why a row that looks
    empty is not, so it is reported whatever languages are wanted.
    """
    if not series_image_paths:
        return []
    if sonarr_episode_id is not None:
        file_canonical = _episode_file_canonical(sonarr_episode_id, ep_file_paths, sonarr_eps_by_id)
        if file_canonical:
            return _sidecars_for_file(series_image_paths, file_canonical)
    return _match_episode_srt_pattern(series_image_paths, episode_number)[1]


def _stale_for_episode(
    *,
    sonarr_episode_id: int | None,
    ep_file_paths: dict[int, str],
    sonarr_eps_by_id: dict[int, dict],
    series_srt_paths: list[str],
    episode_number: str | None,
    missing_subs: list[str],
) -> tuple[bool, list[str]]:
    """Authoritative stale-disk check.

    1. Resolve sonarrEpisodeId → episodeFileId → episodeFile.path via the
       prefetched maps (no per-call network).
    2. Find every sidecar .srt that shares the file's basename stem.
    3. Stale ONLY if a sidecar matches a WANTED language — an English
       sidecar doesn't satisfy a Dutch wanted row.

    Falls back to S<NN>E<NN> substring match if Sonarr didn't give us a
    file path (episode not yet downloaded, or pre-Sonarr-v3 cluster)."""
    if sonarr_episode_id is None or not series_srt_paths:
        return (
            _match_episode_srt_pattern(series_srt_paths, episode_number) if not missing_subs else (False, [])
        )
    file_canonical = _episode_file_canonical(sonarr_episode_id, ep_file_paths, sonarr_eps_by_id)
    if not file_canonical:
        # No file on disk yet → can't be stale; fall back to pattern only
        # if Bazarr's view might be wrong (rare).
        return _match_episode_srt_pattern(series_srt_paths, episode_number)
    sidecars = _sidecars_for_file(series_srt_paths, file_canonical)
    if not sidecars:
        # [2026-05-30] Basename-stem match failed (common when the
        # video and its .srt come from different release groups —
        # e.g. THESYNDiCATE .mkv with iND-en .srt). Fall back to the
        # S<NN>E<NN> pattern match before declaring no sidecar — the
        # pattern is fuzzier but catches release mismatch. Original
        # subarr behaved this way; the v1.0 rewrite over-tightened.
        ep_pattern_hit, pattern_matches = _match_episode_srt_pattern(
            series_srt_paths,
            episode_number,
        )
        if not ep_pattern_hit:
            return False, []
        sidecars = pattern_matches
    # [#118] Normalize BOTH sides to canonical ISO-639-1 before comparing — a
    # '.ger.srt'/'.deu.srt' sidecar must satisfy a 'de' wanted, and '.eng.srt'
    # an 'en' wanted. The old raw `[:2]` truncation made 'eng' != 'en' and
    # 'ger'/'deu' un-matchable, raising phantom gaps for langs already on disk.
    from .langs import normalize_lang

    langs_present = {normalize_lang(l) for l in _langs_in_sidecars(sidecars)}
    wanted_codes = {normalize_lang(c) for c in (missing_subs or []) if c}
    # If no missing-subs language list (shouldn't happen for Bazarr wanted
    # rows but be defensive) → any sidecar counts as stale.
    if not wanted_codes:
        return True, sidecars
    # Stale only if at least one sidecar lang matches what's wanted.
    # 'und' (no lang tag) is ambiguous → don't count as stale unless it's
    # the only sidecar; safer to keep showing the gap.
    satisfying = wanted_codes.intersection(langs_present)
    if satisfying:
        return True, sidecars
    return False, sidecars


def _tags_for(arr_record: dict[str, Any], tag_map: dict[int, str]) -> list[str]:
    return sorted(tag_map.get(t, str(t)) for t in (arr_record.get("tags") or []))


# ───────────────────────────── upstream fetches ─────────────────────────────


async def _fetch_bazarr(bz: BazarrClient, sources: dict) -> tuple[list[dict], list[dict]]:
    if not bz.is_configured():
        sources["bazarr"] = {"ok": False, "configured": False}
        return [], []
    try:
        eps_task = asyncio.create_task(bz.episodes_wanted())
        movs_task = asyncio.create_task(bz.movies_wanted())
        eps = await eps_task
        movs = await movs_task
        sources["bazarr"] = {
            "ok": True,
            "configured": True,
            "episodes_wanted": len(eps),
            "movies_wanted": len(movs),
        }
        return eps, movs
    except IntegrationError as e:
        sources["bazarr"] = {"ok": False, "configured": True, "error": str(e)}
        return [], []


async def _fetch_bazarr_all(bundle: IntegrationBundle, sources: dict) -> tuple[list[dict], list[dict]]:
    """#161 Phase 2: fetch wanted lists from ALL bazarr instances, tag each item
    with its source instance id (`_bazarr_instance`), and record per-instance
    health under sources["bazarr"]["instances"] with a summed/rolled-up top
    level (keeps #286's banner + existing consumers working). Single-instance:
    one instance ("") → identical behaviour + a one-element instances list."""
    all_eps: list[dict] = []
    all_movs: list[dict] = []
    inst_status: list[dict] = []
    for iid, client in bundle._clients["bazarr"].items():
        sub: dict = {}
        eps, movs = await _fetch_bazarr(client, sub)
        for e in eps:
            e["_bazarr_instance"] = iid
        for m in movs:
            m["_bazarr_instance"] = iid
        all_eps.extend(eps)
        all_movs.extend(movs)
        inst_status.append({"id": iid, **sub.get("bazarr", {})})
    configured = [s for s in inst_status if s.get("configured")]
    sources["bazarr"] = {
        "ok": bool(configured) and all(s.get("ok") for s in configured),
        "configured": bool(configured),
        "episodes_wanted": len(all_eps),
        "movies_wanted": len(all_movs),
        "instances": inst_status,
    }
    return all_eps, all_movs


async def _fetch_arr(name: str, client, sources: dict, fetch_fn: str) -> list[dict]:
    # v1.1-B: parallel fetches share `sources` — merge into existing dict
    # instead of replacing, so a concurrent _fetch_wanted_missing's writes
    # survive whichever task completes last.
    entry = sources.setdefault(name, {})
    if not client.is_configured():
        entry.update({"ok": False, "configured": False})
        return []
    try:
        rows = await getattr(client, fetch_fn)()
        entry.update({"ok": True, "configured": True, "count": len(rows)})
        return rows
    except IntegrationError as e:
        entry.update({"ok": False, "configured": True, "error": str(e)})
        return []


async def _fetch_arr_tags(name: str, client, sources: dict) -> dict[int, str]:
    if not client.is_configured():
        return {}
    try:
        rows = await client.tags()
        return {row["id"]: row.get("label", str(row["id"])) for row in rows}
    except IntegrationError as e:
        # Tag fetch is non-fatal; we just lose tag labels.
        sources.setdefault(name, {}).setdefault("warnings", []).append(f"tags: {e}")
        return {}


async def _fetch_wanted_missing(name: str, client, sources: dict) -> set[int]:
    """v1.1-B: Sonarr/Radarr wanted/missing IDs. Returns empty set if the
    integration isn't configured or the call fails — caller treats missing
    data as "everything is actionable" (degraded but not broken)."""
    if not client.is_configured():
        return set()
    try:
        ids = await client.wanted_missing_ids()
        sources.setdefault(name, {})["wanted_missing"] = len(ids)
        return ids
    except IntegrationError as e:
        sources.setdefault(name, {}).setdefault("warnings", []).append(f"wanted/missing: {e}")
        return set()


async def _fetch_recent_imports(name: str, client, sources: dict) -> dict[int, float]:
    """v1.1-I / #117: arr /history?eventType=3 — {id: import_epoch} for files
    imported in the last 24h. The map drives both `just_imported` (membership)
    and the #117 settle-window (the timestamp). Dict keys behave like the old
    set for `x in recent` checks, so callers need no change. The 24h lookback
    bounds the effective settle window (fine for sane minute-scale values)."""
    if not client.is_configured():
        return {}
    try:
        imports = await client.recent_imports_at(hours=24)
        sources.setdefault(name, {})["recent_imports_24h"] = len(imports)
        return imports
    except IntegrationError as e:
        sources.setdefault(name, {}).setdefault("warnings", []).append(f"history: {e}")
        return {}


async def _fetch_calendar_upcoming(client, sources: dict) -> set[int]:
    """v1.1-H: Sonarr /calendar — episodes airing within 48h."""
    if not client.is_configured():
        return set()
    try:
        ids = await client.calendar_upcoming(hours=48)
        sources.setdefault("sonarr", {})["airing_within_48h"] = len(ids)
        return ids
    except IntegrationError as e:
        sources.setdefault("sonarr", {}).setdefault("warnings", []).append(f"calendar: {e}")
        return set()


async def _fetch_plex_audio_hints(plex: Any, titles: set[str], sources: dict) -> dict[str, str]:
    """#12: title_lc → per-show selected audio lang from Plex. Best-effort —
    a failure logs into sources['plex'].warnings and returns {} so the
    coverage build is never blocked on Plex."""
    try:
        hints = await plex.audio_lang_hints(titles)
        sources.setdefault("plex", {})["audio_hints"] = len(hints)
        return hints
    except Exception as e:  # noqa: BLE001 — never let Plex break the build
        sources.setdefault("plex", {}).setdefault("warnings", []).append(f"audio_hints: {e}")
        return {}


async def _fetch_tautulli_activity(t: TautulliClient, sources: dict) -> dict:
    """v1.1-E + v1.1-O Layer 2.5: Tautulli get_activity → set of
    grandparent_title (series) currently streaming + subset where Plex is
    transcoding subtitles + per-title audio-track-language hints.

    The audio-track-language hint is gold: when a user picks "French DTS"
    in Plex, that's authoritative ground truth that the audio IS French,
    regardless of what ffprobe's tag says. Stored as
    {title_lc: lang_code} for later cross-check in _classify_audio_label."""
    out = {
        "now_playing_titles": set(),
        "transcoding_titles": set(),
        "audio_lang_hints": {},  # title_lc → 3-letter ISO from user track choice
    }
    if not t.is_configured():
        return out
    try:
        d = await t.get_activity()
        sessions = d.get("sessions") or []
        for s in sessions:
            title = (s.get("grandparent_title") or s.get("full_title") or "").strip().lower()
            if not title:
                continue
            out["now_playing_titles"].add(title)
            if (s.get("subtitle_decision") or "").lower() == "transcode":
                out["transcoding_titles"].add(title)
            # Layer 2.5: audio track language the user actually picked.
            audio_lang = (
                (s.get("stream_audio_language_code") or s.get("audio_language_code") or "").strip().lower()
            )
            if audio_lang and audio_lang not in ("und", ""):
                out["audio_lang_hints"][title] = audio_lang
        sources.setdefault("tautulli", {})["now_playing"] = len(out["now_playing_titles"])
        sources.setdefault("tautulli", {})["audio_hints"] = len(out["audio_lang_hints"])
    except IntegrationError as e:
        sources.setdefault("tautulli", {}).setdefault("warnings", []).append(f"activity: {e}")
    return out


async def _fetch_tautulli(t: TautulliClient, sources: dict) -> list[dict]:
    # v1.1-E: parallel safety — merge not replace (same fix pattern as _fetch_arr).
    entry = sources.setdefault("tautulli", {})
    if not t.is_configured():
        entry.update({"ok": False, "configured": False})
        return []
    try:
        rows = await t.history(length=500, days=30)
        entry.update({"ok": True, "configured": True, "history_rows": len(rows)})
        return rows
    except IntegrationError as e:
        entry.update({"ok": False, "configured": True, "error": str(e)})
        return []


# ───────────────────────────── scoring ──────────────────────────────────────


def _tautulli_signals(history: list[dict]) -> dict[str, dict]:
    """Aggregate history by grandparent (series). Returns
    {grandparent_title_lower: {last_played: epoch, plays_30d: int}}.

    Title-based join because Sonarr ids and Tautulli rating_keys don't
    naturally line up (would need a TVDB↔TMDB↔ratingKey lookup table
    which is v1.2 territory). Title match is lossy but cheap and
    surfaces the obvious wins.
    """
    out: dict[str, dict] = {}
    now = time.time()
    for row in history:
        if row.get("media_type") != "episode":
            continue
        gp = (row.get("grandparent_title") or "").strip().lower()
        if not gp:
            continue
        date = row.get("date") or 0
        agg = out.setdefault(gp, {"last_played": 0, "plays_30d": 0})
        if date > agg["last_played"]:
            agg["last_played"] = date
        if now - date <= 30 * 86400:
            agg["plays_30d"] += 1
    return out


def _episode_filename_pattern(episode_number: str | None) -> str | None:
    """Convert Bazarr's "1x3" → "S01E03" regex pattern for filename matching.
    Returns None if unparseable."""
    if not episode_number or "x" not in episode_number:
        return None
    try:
        season, episode = episode_number.split("x")
        return f"S{int(season):02d}E{int(episode):02d}".lower()
    except (ValueError, TypeError):
        return None


def _attach_probe_episode(
    item: CoverageItem,
    idx: dict[str, list],
    tautulli_hints: dict[str, str] | None = None,
    user_verifications: dict[str, str] | None = None,
    failed_idx: dict[str, list] | None = None,
    plex_hints: dict[str, str] | None = None,
    whisper_verifications: dict[str, str] | None = None,
) -> None:
    """Attach this episode's probe and mark it verified; on no probe, mark
    probe_failed if the probe was recorded as failing, else leave it unprobed
    (the probe-gate then buckets it).

    #561: when Sonarr has resolved the episode's file (`file_canonical_path`),
    only a probe of THAT exact path counts. Before, the match searched basenames
    for an SxxExx token, which date-named files (`Show - 2026-09-08.mkv`) never
    contain, so their valid cached probe was never attached and the row sat in
    Analyzing forever; and an old release still in the cache, carrying the same
    token, could verify the row with the wrong file's audio. The token search
    remains only for rows with no resolved file. Same rule as the movie side
    (#497)."""
    if item.file_canonical_path:
        exact = item.file_canonical_path
        # The index lists each probe under every ancestor folder, so the file's
        # own folder finds it whatever the row's series prefix is.
        folder = exact.rsplit("/", 1)[0]
        for file_canonical, probe in idx.get(folder) or []:
            if file_canonical == exact:
                _apply_episode_probe(
                    item,
                    file_canonical,
                    probe,
                    tautulli_hints=tautulli_hints,
                    user_verifications=user_verifications,
                    plex_hints=plex_hints,
                    whisper_verifications=whisper_verifications,
                )
                return
        if exact in ((failed_idx or {}).get(folder) or []):
            item.verification_state = "probe_failed"
        return

    if not item.canonical_path:
        return
    pattern = _episode_filename_pattern(item.episode_number)
    if not pattern:
        return
    for file_canonical, probe in idx.get(item.canonical_path) or []:
        basename = file_canonical.rsplit("/", 1)[-1].lower()
        if pattern in basename:
            _apply_episode_probe(
                item,
                file_canonical,
                probe,
                tautulli_hints=tautulli_hints,
                user_verifications=user_verifications,
                plex_hints=plex_hints,
                whisper_verifications=whisper_verifications,
            )
            return
    # No successful probe matched — was this episode a probe FAILURE?
    for failed_canonical in (failed_idx or {}).get(item.canonical_path) or []:
        if pattern in failed_canonical.rsplit("/", 1)[-1].lower():
            item.verification_state = "probe_failed"
            return
    # else: leave default "unprobed"


def _apply_episode_probe(
    item: CoverageItem,
    file_canonical: str,
    probe: Any,
    *,
    tautulli_hints: dict[str, str] | None,
    user_verifications: dict[str, str] | None,
    plex_hints: dict[str, str] | None,
    whisper_verifications: dict[str, str] | None,
) -> None:
    """Copy a matched probe's facts onto the row and mark it verified."""
    from .media_probe import audio_lang_summary_with_titles, english_track_summary

    item.file_canonical_path = file_canonical
    item.embedded_en = english_track_summary(probe)
    langs, notes = audio_lang_summary_with_titles(probe)
    item.audio_langs = langs
    item.audio_tracks = [(a.language, bool(a.default)) for a in probe.audio]
    if notes:
        item.audio_label_notes.extend(notes)
    _classify_audio_label(
        item,
        tautulli_hints=tautulli_hints,
        user_verifications=user_verifications,
        plex_hints=plex_hints,
        whisper_verifications=whisper_verifications,
    )
    _apply_track_mismatch(item, probe)
    item.verification_state = "verified"


def _attach_probe_movie(
    item: CoverageItem,
    idx: dict[str, list],
    tautulli_hints: dict[str, str] | None = None,
    user_verifications: dict[str, str] | None = None,
    failed_idx: dict[str, list] | None = None,
    plex_hints: dict[str, str] | None = None,
    whisper_verifications: dict[str, str] | None = None,
) -> None:
    """Movies: a single video file lives directly under the movie dir.
    First probe under the movie's canonical wins → verified. No probe but a
    recorded failure → probe_failed. Otherwise unprobed."""
    from .media_probe import audio_lang_summary_with_titles, english_track_summary

    if not item.canonical_path:
        return
    candidates = idx.get(item.canonical_path) or []
    # [#497] The index is keyed by the movie DIRECTORY, so a renamed or replaced
    # movie can leave a probe entry for the OLD file sitting beside the current
    # one. Taking candidates[0] unconditionally could therefore attach the old
    # file's audio and subtitle facts to this row and mark it verified.
    #
    # Where the row already knows its own file, require the probe to be for that
    # file. The Radarr construction path sets file_canonical_path explicitly; the
    # Bazarr-wanted path does not, and with nothing to match against the first
    # candidate still wins exactly as before. This is the movie-side parity of
    # the filename filter the episode path has always had.
    #
    # Filtered BEFORE the emptiness check on purpose: a probe of a different file
    # must leave the row unprobed (so it can be probed properly) rather than
    # verified against the wrong data, while a genuinely recorded probe FAILURE
    # still surfaces as probe_failed.
    if item.file_canonical_path:
        candidates = [c for c in candidates if c[0] == item.file_canonical_path]
    if not candidates:
        if (failed_idx or {}).get(item.canonical_path):
            item.verification_state = "probe_failed"
        return
    file_canonical, probe = candidates[0]
    item.file_canonical_path = file_canonical
    item.embedded_en = english_track_summary(probe)
    langs, notes = audio_lang_summary_with_titles(probe)
    item.audio_langs = langs
    item.audio_tracks = [(a.language, bool(a.default)) for a in probe.audio]
    if notes:
        item.audio_label_notes.extend(notes)
    _classify_audio_label(
        item,
        tautulli_hints=tautulli_hints,
        user_verifications=user_verifications,
        plex_hints=plex_hints,
        whisper_verifications=whisper_verifications,
    )
    _apply_track_mismatch(item, probe)
    item.verification_state = "verified"


def _classify_audio_label(
    item: CoverageItem,
    tautulli_hints: dict[str, str] | None = None,
    user_verifications: dict[str, str] | None = None,
    plex_hints: dict[str, str] | None = None,
    whisper_verifications: dict[str, str] | None = None,
) -> None:
    """v1.1-O: cross-check audio_langs against Sonarr/Radarr originalLanguage.

    Three outcomes:
    - `audio_label_unknown` = ffprobe found NO language data at all (only "und",
      or empty) → no signal to trust; needs Whisper/review.
    - `audio_label_suspect` = original language is foreign (non-English) but
      every detected audio track is English → likely encoder defaulted to
      "eng" instead of tagging the real language. UI should warn before
      auto-suppressing this row from the queue.
    - Neither flag → either English-original content (expected), or audio
      data agrees with originalLanguage (good).

    Layer 2.5: if Tautulli reports the user picked a specific audio track
    in Plex for this title, that's authoritative — overrides ffprobe entirely
    for the audio_langs field and clears the suspect flag.

    The notes list (already populated by the title-fallback parser) is
    appended to so the UI can show the full evidence trail."""
    # Layer 0 (absolute): user verification beats everything.
    file_path = item.file_canonical_path
    if user_verifications and file_path and file_path in user_verifications:
        from .langs import normalize_lang

        confirmed = user_verifications[file_path]
        prior = [l for l in (item.audio_langs or []) if l and l.lower() not in ("", "und")]
        item.audio_langs = [confirmed]
        note = f"user-confirmed: {confirmed!r}"
        # #90 (C): a verification that disagrees with the file's tag is a
        # mismatch too ("you said X, tag said Y") — show the same dot.
        if prior and normalize_lang(confirmed) not in {normalize_lang(l) for l in prior}:
            note += f" — tags claimed {prior}"
            item.audio_label_whisper_mismatch = True
        item.audio_label_notes.append(note)
        item.audio_label_suspect = False
        item.audio_label_unknown = False
        item.audio_verified = True
        item.audio_source = "user"  # refined to whisper/auto in the post-pass
        return
    # Layer 1 (#90): Whisper-verified spoken language — subarr LISTENED to the
    # audio (robust multi-chunk detect), so it beats tag-derived Plex/Tautulli
    # picks (which inherit the file's mislabel) and the ffprobe tag; it sits
    # below an explicit user confirmation. DORMANT until verifications are
    # supplied (the on-demand trigger is slice 3) → no behaviour change yet.
    if whisper_verifications and file_path and file_path in whisper_verifications:
        from .langs import normalize_lang

        verified = (whisper_verifications[file_path] or "").lower()
        prior = [l for l in (item.audio_langs or []) if l and l.lower() not in ("", "und")]
        item.audio_langs = [verified]
        note = f"Whisper-verified audio = {verified!r} (heard the audio; overrides tags)"
        if prior and verified not in {normalize_lang(l) for l in prior}:
            note += f" — tags claimed {prior}, but the audio is {verified!r}"
            item.audio_label_whisper_mismatch = True
        item.audio_label_notes.append(note)
        item.audio_label_suspect = False
        item.audio_label_unknown = False
        # NOTE: deliberately NOT setting audio_verified — that flag is coupled to
        # USER-propagated-to-Sonarr semantics (drives the "awaiting Bazarr sync"
        # reason, and the frontend badge treats it as 'user'). A machine
        # detection signals via audio_source="whisper" instead, so it badges as
        # the Whisper ✓ tier and never claims a Sonarr propagation it didn't do.
        item.audio_source = "whisper"
        return
    title_lc = (item.title or "").strip().lower()
    if tautulli_hints and title_lc in tautulli_hints:
        plex_lang = tautulli_hints[title_lc]
        # User picked this in Plex → that's the actual audio. Authoritative.
        item.audio_langs = [plex_lang]
        item.audio_label_notes.append(f"Plex audio-track pick = {plex_lang!r} (overrides ffprobe)")
        item.audio_label_suspect = False
        item.audio_label_unknown = False
        item.audio_source = "plex"
        return
    # Layer 2.6 (#12): the user's persisted per-show audio pick, read
    # directly from Plex metadata (selected audio stream). Below Tautulli-
    # live (which reflects the freshest in-session choice) but above the
    # ffprobe heuristics. Authoritative when present — same treatment as
    # the Tautulli pick, since both are the user's deliberate Plex choice.
    if plex_hints and title_lc in plex_hints:
        plex_lang = plex_hints[title_lc]
        item.audio_langs = [plex_lang]
        item.audio_label_notes.append(
            f"Plex selected-audio = {plex_lang!r} (per-show pick, overrides ffprobe)"
        )
        item.audio_label_suspect = False
        item.audio_label_unknown = False
        item.audio_source = "plex"
        return
    # [#118] Normalize audio tags to ISO-639-1 so the English-on-foreign-show
    # suspect check below catches eng/en-US, not just the bare 'en'/'eng' forms.
    from .langs import normalize_lang

    langs = [normalize_lang(l) or "und" for l in (item.audio_langs or [])]
    only_und = bool(langs) and all(l in ("", "und") for l in langs)
    no_data = not langs
    if only_und or no_data:
        item.audio_label_unknown = True
        item.audio_label_notes.append("no audio language metadata — encoder didn't tag the stream")
        return
    orig = (item.original_language or "").strip().lower()
    # Foreign originals: anything that isn't English.
    if orig and orig != "english":
        non_und = [l for l in langs if l not in ("", "und")]
        # Suspect when EVERY identified track is English on a foreign show.
        if non_und and all(l == "en" for l in non_und):  # langs are normalized
            item.audio_label_suspect = True
            item.audio_label_notes.append(
                f"originalLanguage={item.original_language!r} but audio tags "
                f"are all English ({non_und}) — likely encoder default"
            )
    # No higher-trust source fired (user/Plex returned early; suspect/unknown
    # set their flags) and we have a usable tag → the language came from the
    # file's ffprobe metadata only. Lowest trust — the UI badge shows it muted.
    if (
        item.audio_source is None
        and not item.audio_label_unknown
        and not item.audio_label_suspect
        and any(l not in ("", "und") for l in langs)
    ):
        item.audio_source = "ffprobe"


def _apply_track_mismatch(item: CoverageItem, probe) -> None:
    """#159: flag a default-audio-track / original-language mismatch on .mkv
    files where a swap target exists. Dismissed files are cleared in a later
    central pass (mirrors the #140 mixed-dismiss handling)."""
    from .media_probe import detect_default_track_mismatch

    fp = item.file_canonical_path or ""
    if not fp.lower().endswith(".mkv"):
        return  # the mkvpropedit default-flag swap is Matroska-only
    m = detect_default_track_mismatch(probe.audio, item.original_language)
    if m is None:
        return
    item.default_track_mismatch = True
    item.mismatch_default_track_lang = m.default_lang
    item.mismatch_native_track_lang = m.native_lang
    item.mismatch_native_audio_ordinal = m.native_audio_ordinal
    item.audio_label_notes.append(
        f"default audio track is {m.default_lang!r} but this is a "
        f"{(item.original_language or m.native_lang)!r} title — the original-"
        f"language track (a{m.native_audio_ordinal}) should be default to avoid "
        f"double-translated subtitles"
    )


class _SeriesIntentLookup(dict):
    """A {canonical_path: value} map that, on a miss, falls back to the
    longest series-intent prefix that the looked-up path starts with.

    #69: the coverage build loads verifications in BULK (get_all_as_lookup),
    which deliberately does NOT flatten series intents into one synthetic row
    per episode — that would be O(declared series x episodes) and would go
    stale the instant a new episode is added. Instead we keep the per-file
    rows as the fast exact-match layer and resolve series-intent inheritance
    lazily here. The net effect: a NEW episode under a declared-language
    series auto-resolves as verified during the coverage build, without any
    per-file re-verification — which is exactly the issue's intent.

    Per-file rows always win because dict exact-match short-circuits before
    the prefix fallback ever runs.
    """

    __slots__ = ("_intents",)

    def __init__(self, base: dict, intents: list[tuple[str, str]]):
        super().__init__(base)
        # Longest prefix first so the most specific declaration wins.
        self._intents = sorted(intents, key=lambda t: len(t[0]), reverse=True)

    def __bool__(self) -> bool:
        # Truthy if EITHER per-file rows OR series intents exist — callers
        # guard with `if user_verifications and ...`, and an intents-only
        # store (no per-file rows yet) must still be consulted (#69).
        return bool(len(self) or self._intents)

    def _match_intent(self, key) -> str | None:
        if not isinstance(key, str):
            return None
        for prefix, value in self._intents:
            if key.startswith(prefix):
                return value
        return None

    def __contains__(self, key) -> bool:  # type: ignore[override]
        if super().__contains__(key):
            return True
        return self._match_intent(key) is not None

    def __missing__(self, key):
        value = self._match_intent(key)
        if value is None:
            raise KeyError(key)
        return value

    def get(self, key, default=None):  # type: ignore[override]
        if super().__contains__(key):
            return super().__getitem__(key)
        value = self._match_intent(key)
        return value if value is not None else default


def _read_post_pass_lookups(audio_lang_store: Any):
    """Fetch the post-pass store lookups the coverage build applies at the end.

    Runs in a single worker thread (#626): five synchronous SQLite reads on the
    event loop stall it on a large library. Each read keeps its own fallback
    here so one failing query never stops the others.
    """
    try:
        multi_map = audio_lang_store.get_all_multi_as_lookup()
    except Exception:  # noqa: BLE001 — a transient DB read must not block the build
        log.warning("multilingual lookup failed; skipping suppression this build", exc_info=True)
        multi_map = None
    try:
        carried = audio_lang_store.get_carried_lookup()
    except Exception:  # noqa: BLE001 — a note must never block the build
        log.warning("carried-verdict lookup failed; skipping notes this build", exc_info=True)
        carried = None
    try:
        mixed_dismissed = audio_lang_store.get_mixed_dismissed_set()
    except Exception:  # noqa: BLE001 — never let this block a coverage build
        mixed_dismissed = set()
    try:
        tm_dismissed = audio_lang_store.get_track_mismatch_dismissed_set()
    except Exception:  # noqa: BLE001 — never let this block a coverage build
        tm_dismissed = set()
    try:
        ignored_titles = audio_lang_store.get_ignored_titles_set()
    except Exception:  # noqa: BLE001 — never let this block a coverage build
        ignored_titles = set()
    return multi_map, carried, mixed_dismissed, tm_dismissed, ignored_titles


def _build_verification_lookup(audio_lang_store: Any):
    """Build the (user_verifications, verification_sources) pair the coverage
    build feeds to _classify_audio_label / _refine_audio_sources.

    Per-file verifications are the exact-match fast path; declared series
    intents are layered underneath via longest-prefix fallback (#69) so new
    episodes of a declared series inherit the language automatically.
    """
    if audio_lang_store is None:
        return {}, {}
    base_langs = audio_lang_store.get_all_as_lookup()
    base_sources = audio_lang_store.get_all_sources_as_lookup()
    intents = audio_lang_store.list_series_intents()
    lang_intents: list[tuple[str, str]] = [(i["series_prefix"], i["lang_code"]) for i in intents]
    # Source string mirrors the per-path get() inheritance label so the UI
    # badge (via _refine_audio_sources -> "user") and any source-aware
    # consumer treats inherited rows as user-sourced.
    source_intents: list[tuple[str, str]] = [
        (i["series_prefix"], f"series_intent:{i.get('source', 'user')}") for i in intents
    ]
    user_verifications = _SeriesIntentLookup(base_langs, lang_intents)
    verification_sources = _SeriesIntentLookup(base_sources, source_intents)
    return user_verifications, verification_sources


def _refine_audio_sources(items: list, verification_sources: dict) -> None:
    """Post-pass: _classify set audio_source='user' for any store-verified hit;
    refine it to the ACTUAL verification source so the UI badge distinguishes
    user-verified from machine-detected (Whisper) audio. In place."""

    def _map(raw: str) -> str:
        r = raw.lower()
        if r.startswith("series_intent"):
            return "user"  # inherited from a user's series declaration
        if "whisper" in r or "auto" in r:
            return "whisper"  # machine multi-chunk detect
        return "user"

    for it in items:
        s = verification_sources.get(it.file_canonical_path)
        if s:
            it.audio_source = _map(s)


def _annotate_carried_verdicts(items: list, carried: dict[str, str] | None) -> None:
    """#563 post-pass: say so on a row whose verdict was carried over from the
    file Sonarr/Radarr replaced, so a wrong carry-over can be seen and
    corrected in Review. In place."""
    if not carried:
        return
    for it in items:
        old = carried.get(it.file_canonical_path or "")
        if old:
            it.audio_label_notes.append(
                f"language carried over from your verdict on the previous file ({old.rsplit('/', 1)[-1]})"
            )


def _apply_multilingual_verifications(items: list, multi_verifications: dict[str, list[str]] | None) -> None:
    """#357 post-pass: a confident-multilingual verdict (>=2 stored lang_codes)
    is the ANSWER, not a mislabel. Surface the ordered set and suppress the false
    suspect alarm. Runs AFTER _refine_audio_sources (which would otherwise remap
    the 'auto-high-conf-multi' source to 'whisper'). Membership in the map
    reflects the LATEST stored verdict — a user single-correction flips the row
    back to lang_class='single' and drops it here — so priority is preserved."""
    if not multi_verifications:
        return
    for it in items:
        codes = multi_verifications.get(it.file_canonical_path)
        if not codes or len(codes) < 2:
            continue
        it.audio_langs = list(codes)
        it.audio_lang_codes = list(codes)
        it.audio_source = "multilingual"
        it.audio_label_suspect = False
        it.audio_label_unknown = False
        note = (
            "multilingual audio ("
            + "·".join(codes)
            + ") - confident multi-language detection, not a mislabel"
        )
        if note not in it.audio_label_notes:
            it.audio_label_notes.append(note)


# #140: audio sources we trust enough to feed the mis-grouped detector. ffprobe
# tags are deliberately excluded — they're the unreliable signal this check
# exists to see past (subgen/Sonarr/Bazarr already trust the tag; we only
# believe what subarr LISTENED to via Whisper, or what the user confirmed).
_HIGH_TRUST_AUDIO_SOURCES = {"user", "whisper"}


def _mixed_series_key(item: "CoverageItem") -> str | None:
    """Stable grouping key for an episode's parent series. Prefer the Sonarr
    series id; fall back to the series directory path."""
    if item.bazarr_sonarr_id is not None:
        return f"sid:{item.bazarr_sonarr_id}"
    return item.canonical_path or None


def _drop_ignored_titles(items: list, ignored: set[str]) -> tuple[list, int]:
    """#316: remove rows for user-ignored titles. `ignored` holds movie
    file_canonical_paths (exact match) and TV series prefixes ending in '/'
    (prefix match). Returns (kept_items, dropped_count). Pure + cheap when the
    ignore set is empty (the common case)."""
    if not ignored:
        return items, 0
    exact = {k for k in ignored if not k.endswith("/")}
    prefixes = tuple(k for k in ignored if k.endswith("/"))
    kept: list = []
    dropped = 0
    for it in items:
        p = it.file_canonical_path or it.canonical_path or ""
        if p in exact or (prefixes and p.startswith(prefixes)):
            dropped += 1
            continue
        kept.append(it)
    return kept, dropped


def _flag_mixed_language_series(items: list, dismissed_series: set[str] | None = None) -> int:
    """#140: flag series that contain ≥2 distinct NON-English high-trust spoken
    languages — the signature of two different shows merged into one Sonarr
    series (e.g. S01E04 Korean, S01E16 Russian). Mutates matching episodes'
    `series_mixed_languages`/`series_mixed_langs`. Returns the count of flagged
    series (for the sources summary).

    Precision guardrails:
      - Only high-trust per-episode languages count (user/whisper), never the
        ffprobe tag — the exact thing that's wrong in a mis-grouped folder.
      - English is excluded: a foreign show + an English dub is legitimate and
        common; we fire only on multiple FOREIGN tongues, which a single real
        show essentially never has.
      - Per-series user dismiss (by series dir) suppresses known-legit cases
        (genuine multilingual anthologies).
    """
    from collections import defaultdict
    from .langs import normalize_lang

    dismissed = dismissed_series or set()
    groups: dict[str, list] = defaultdict(list)
    for it in items:
        if it.media_type != "episode":
            continue
        key = _mixed_series_key(it)
        if key:
            groups[key].append(it)

    flagged = 0
    for group in groups.values():
        foreign: set[str] = set()
        for it in group:
            if it.audio_source == "multilingual" and it.audio_langs:
                # #357: a multilingual episode contributes its first FOREIGN code,
                # preserving the pre-#357 tally (it used to be a single whisper
                # row). Folding the WHOLE set in would false-flag a genuinely
                # multilingual series, so take just the primary foreign language.
                code = next(
                    (c for c in (normalize_lang(x) for x in it.audio_langs) if c and c not in ("und", "en")),
                    None,
                )
                if code:
                    foreign.add(code)
            elif it.audio_source in _HIGH_TRUST_AUDIO_SOURCES and it.audio_langs:
                code = normalize_lang(it.audio_langs[0])
                if code and code not in ("und", "en"):
                    foreign.add(code)
        if len(foreign) < 2:
            continue
        # Dismiss is keyed by the series directory (the stable, user-visible id).
        series_dir = next((it.canonical_path for it in group if it.canonical_path), None)
        if series_dir and series_dir in dismissed:
            continue
        ordered = sorted(foreign)
        for it in group:
            it.series_mixed_languages = True
            it.series_mixed_langs = ordered
        flagged += 1
    return flagged


def _import_ts_of(recent: Any, key: int | None) -> float | None:
    """#117: pull the import epoch for `key` from a recent-imports map. The
    map is normally {id: ts}; tolerate a plain set (older callers / tests) by
    returning None (no timestamp available → never settling)."""
    if key is None or not isinstance(recent, dict):
        return None
    return recent.get(key)


_override_log = logging.getLogger(__name__ + ".per_file_override")
# The resolver logs an INFO line per forwarded override. The feeder wants it; a
# coverage build would emit it once per row, every refresh.
_override_log.setLevel(logging.WARNING)


def _per_file_forced_lookup(audio_lang_store: Any, subgen_caps: Any):
    """[#633] canonical -> the audio_language_override the feeder would send.

    The same resolver call the feeder makes (submission_language.resolve_submission),
    with the same skip list, so gate and dispatch agree on the forced language.
    """
    from .audio_lang_store import resolve_audio_language_override

    skip = getattr(subgen_caps, "skip_audio_languages", None)

    def lookup(canonical: str) -> str | None:
        if audio_lang_store is None:
            return None
        return resolve_audio_language_override(
            audio_lang_store,
            canonical,
            caller="coverage",
            log=_override_log,
            skip_audio_languages=skip,
        )

    return lookup


def _per_file_forced_map(audio_lang_store: Any, subgen_caps: Any, paths: Any):
    """[#633] Resolve the feeder's override for every path ONCE and return a
    dict-backed lookup, so `_score` (run per row on the event loop) never touches
    the store. Run this in a worker thread: it is one SQLite read per path."""
    live = _per_file_forced_lookup(audio_lang_store, subgen_caps)
    resolved = {p: live(p) for p in paths}
    return lambda canonical: resolved.get(canonical)


def _score(
    item: CoverageItem,
    signals: dict[str, dict],
    *,
    now_playing_titles: set[str] | None = None,
    just_imported_eps: set[int] | None = None,
    just_imported_movies: set[int] | None = None,
    airing_soon_eps: set[int] | None = None,
    transcoding_titles: set[str] | None = None,
    ignore_forced_subtitles: bool = False,
    ignore_image_subtitles: bool = False,
    # [#505] subgen's global TRANSCRIBE_OR_TRANSLATE, as advertised by v4.29+.
    # None means not advertised, which must gate nothing.
    subgen_output_task: str | None = None,
    # [#633] per-file transcribe/translate: the active configuration (or None,
    # which leaves the gate exactly as it was) and a lookup of the verified-
    # language override the feeder would send for a file.
    per_file_task: Any = None,
    per_file_forced: Any = None,
) -> None:
    s = 0
    reasons: list[str] = []
    # v1.1-E: NOW PLAYING boost — strongest signal there is. If Plex is
    # streaming this title RIGHT NOW, queue it.
    title_lc = item.title.strip().lower()
    if now_playing_titles and title_lc in now_playing_titles:
        s += 2000
        reasons.append("PLAYING NOW")
        # v1.1-E++: even stronger if Plex is transcoding subs (CPU burn).
        if transcoding_titles and title_lc in transcoding_titles:
            s += 1000
            reasons.append("Plex transcoding subs — burn signal")
        # Mark for the UI chip
        item.now_playing = True
    # v1.1-I: just imported in last 24h — Sonarr/Radarr say a file just
    # landed; this is when watch likelihood peaks.
    if just_imported_eps and item.bazarr_episode_id in just_imported_eps:
        s += 800
        reasons.append("just imported (<24h)")
        item.just_imported = True
        item.import_ts = _import_ts_of(just_imported_eps, item.bazarr_episode_id)
    elif just_imported_movies and item.bazarr_radarr_id in just_imported_movies:
        s += 800
        reasons.append("just imported (<24h)")
        item.just_imported = True
        item.import_ts = _import_ts_of(just_imported_movies, item.bazarr_radarr_id)
    # v1.1-H: airs within 48h — pre-warm the queue so subs are ready when
    # the episode hits disk.
    if airing_soon_eps and item.bazarr_episode_id in airing_soon_eps:
        s += 400
        reasons.append("airs within 48h")
        item.airing_soon = True
    sig = signals.get(title_lc)
    if sig:
        age_days = (time.time() - sig["last_played"]) / 86400.0 if sig["last_played"] else 9999
        if age_days <= 7:
            s += 1000
            reasons.append(f"watched in last 7d ({age_days:.0f}d)")
        elif age_days <= 30:
            s += 500
            reasons.append(f"watched in last 30d ({age_days:.0f}d)")
        if sig["plays_30d"] > 3:
            s += 200
            reasons.append(f"{sig['plays_30d']} plays in 30d")
    if item.original_language and item.original_language.lower() != "english":
        s += 100
        reasons.append(f"non-english ({item.original_language})")
    if item.monitored:
        s += 50
        reasons.append("monitored")
    if item.has_sub_on_disk:
        # Strong negative — disk has a sub, Bazarr's view is stale. Flip
        # suggest_bazarr_rescan too so the UI can offer the →Bazarr action
        # (the existing /api/bazarr/sync-disk endpoint).
        s -= 5000
        reasons.append("stale: disk already has .srt (Bazarr needs scan-disk)")
        item.suggest_bazarr_rescan = True
    if item.sidecar_no_lang:
        s -= 5000
        reasons.append("sidecar .srt has no language in its filename")
    # v1.1 hotfix + 2026-05-27 SDH collapse: SDH counts the same as a
    # clean English track for scoring purposes (an SDH track IS English).
    # Forced + commentary tracks remain partial (those genuinely aren't
    # full subs for the show).
    if item.embedded_en in {"EN", "EN(SDH)"}:
        s -= 3000
        label = "full English" if item.embedded_en == "EN" else "English SDH"
        reasons.append(f"embedded: {label} sub in file (Bazarr missed it)")
        item.suggest_bazarr_rescan = True
    elif item.embedded_en in {"EN(forced)", "EN(commentary)", "EN(image)"}:
        s -= 500
        reasons.append(f"embedded: {item.embedded_en} — partial coverage")
        # #79: forced-only EN is only an ACTIONABLE gap if the connected
        # subgen will actually fill it (IGNORE_FORCED_SUBTITLES on). With the
        # cap off, subgen SKIPS forced-only files — so flag a distinct,
        # non-actionable state + reason instead of dangling an un-fillable gap.
        # The cap governs FORCED subs only; commentary tracks are untouched.
        if item.embedded_en == "EN(forced)" and not ignore_forced_subtitles:
            item.forced_only_subgen_will_skip = True
            reasons.append(
                "subgen will skip this (forced-only EN) — "
                "enable IGNORE_FORCED_SUBTITLES on subgen to transcribe it"
            )
        # [#458] Same trap as #79, different cause. subgen's
        # has_internal_subtitle_in_language() matches on stream type +
        # language tag and never looks at the CODEC, so a bitmap track
        # tagged "eng" makes it skip the file. The gap is real -- a picture
        # is not text -- but nothing subarr can send today will fill it, so
        # say that plainly instead of dangling an un-fillable gap.
        if item.embedded_en == "EN(image)" and not ignore_image_subtitles:
            item.image_only_subgen_will_skip = True
            reasons.append(
                "subgen will skip this (English subs are image-based, PGS/VobSub)"
                " — enable IGNORE_IMAGE_SUBTITLES on subgen to transcribe it"
            )
    # [#594] A complete external .idx/.sub pair is partial coverage for the
    # same reason an embedded bitmap track is: a picture is not text. Scored
    # like the embedded case so the same real situation is not ranked two ways.
    if item.image_subs_on_disk and item.embedded_en != "EN(image)":
        s -= 500
        reasons.append(f"disk: external image subs ({item.image_subs_on_disk[0]}) — partial coverage")
        # Whether the gap is FILLABLE turns on the filename, not the codec.
        # subgen's has_external_subtitle_in_language() does list .idx/.sub, but
        # only counts one as coverage when a language token is parseable from
        # the name -- so a multilingual `Movie.idx` gets transcribed while
        # `Movie.en.idx` is skipped. Flagging every pair unfillable would be
        # wrong for the common case and would strand a real, fillable gap.
        _stem = (item.file_canonical_path or "").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if _stem and not ignore_image_subtitles:
            if any(_is_en_sidecar_for(n, _stem, (".idx",)) for n in item.image_subs_on_disk):
                item.image_only_subgen_will_skip = True
                reasons.append(
                    "subgen will skip this (external English image subs, PGS/VobSub)"
                    " — enable IGNORE_IMAGE_SUBTITLES on subgen to transcribe it"
                )
    # [#505] Can this subgen produce ANY language this row is waiting for?
    # Only gates when the answer is knowable: an instance that does not
    # advertise its mode, or a file whose audio language is untagged in
    # transcribe mode, both read as unknown and are left alone. A row wanting
    # several languages is NOT gated if even one is producible, because the
    # producible half is real work worth queueing.
    from .subgen_client import producible_subtitle_languages

    _producible = producible_subtitle_languages(subgen_output_task, item.audio_langs)
    # [#633] With per-file tasks active, the task dispatch will send for THIS
    # file decides what it can produce: {L} for transcribe, {en} for translate.
    # W (the wanted languages) only picks the task. The intersection with the
    # row's missing_subtitles below is unchanged.
    if per_file_task is not None and item.audio_tracks:
        from .langs import normalize_lang as _nl
        from .per_file_task import choose_task, producible_for_task, resolve_source_language

        _forced = (
            per_file_forced(item.file_canonical_path)
            if per_file_forced and item.file_canonical_path
            else None
        )
        _source = resolve_source_language(
            item.audio_tracks,
            forced=_nl(_forced) if _forced else None,
            force_detected=per_file_task.force_detected,
            preferred=per_file_task.preferred,
        )
        _task = choose_task(_source, per_file_task.wanted)
        if _task is not None:
            _producible = producible_for_task(_task, _source)
            reasons.append(f"per-file task: {_task} ({_source} audio)")
    if _producible is not None and item.missing_subtitles:
        from .langs import normalize_lang

        _wanted = {c for c in (normalize_lang(x) for x in item.missing_subtitles if x) if c}
        if _wanted and not (_wanted & _producible):
            item.wanted_lang_subgen_cannot_produce = True
            reasons.append(
                f"subgen cannot produce {sorted(_wanted)} (it writes "
                f"{sorted(_producible)} only) - queueing this would be refused"
            )
    item.score = s
    item.score_reasons = reasons


# ───────────────────────────── main entrypoint ──────────────────────────────


def _disqualify_unsupported(items: list[CoverageItem]) -> None:
    """#96/#62: mark disc-image / non-video containers (e.g. a multi-episode
    .iso, which resolves via Sonarr's episodeFile to one disc path for every
    episode it holds) as 'unsupported' — ffprobe can't give per-episode audio
    and subgen can't transcribe it per-episode, so it can never become a real
    gap. This drops it OUT of the "Analyzing" bucket (where it would sit
    forever, since the probe walker skips non-video extensions) instead of
    presenting it as actionable. Folders / unresolved files are a SEPARATE
    resolution gap and intentionally untouched. Already-verified rows are left
    alone. Mutates in place.

    #560: a resolved episode/movie FILE whose format is on neither list (not a
    video subarr can probe, not a known disc image) is also unsupported. It was
    left 'unprobed', and eager-probe never picks such a file, so it sat in
    Analyzing forever. Only `file_canonical_path` is judged this way: an
    unresolved row's `canonical_path` is a folder, and a folder like `Mr. Robot`
    has a "suffix" too."""
    for it in items:
        if it.verification_state == "verified":
            continue
        cand = it.file_canonical_path or it.canonical_path or ""
        if cand and Path(cand).suffix.lower() in UNSUPPORTED_EXTS:
            it.verification_state = "unsupported"
            continue
        resolved = it.file_canonical_path or ""
        suffix = Path(resolved).suffix.lower() if resolved else ""
        if suffix and suffix not in VIDEO_EXTS:
            it.verification_state = "unsupported"


def _rollup_arr_health(instances: list[dict]) -> dict:
    """#365: roll a list of per-instance arr health dicts into a back-compat top
    level: ok = all configured instances ok, configured = any configured, numeric
    keys summed, warnings/errors concatenated, plus the `instances` list. A single
    instance reproduces the old flat shape + a one-element `instances` list."""
    configured = [h for h in instances if h.get("configured")]
    roll: dict = {
        "ok": bool(configured) and all(h.get("ok") for h in configured),
        "configured": bool(configured),
        "instances": instances,
    }
    for key in ("count", "wanted_missing", "recent_imports_24h", "airing_within_48h"):
        vals = [h[key] for h in instances if isinstance(h.get(key), int)]
        if vals:
            roll[key] = sum(vals)
    warnings = [w for h in instances for w in h.get("warnings", [])]
    if warnings:
        roll["warnings"] = warnings
    errors = [f"[{h.get('id') or '0'}] {h['error']}" for h in instances if h.get("error")]
    if errors:
        roll["error"] = "; ".join(errors)
    return roll


def _bazarr_routing(libraries) -> tuple[dict[str, str], dict[str, str]]:
    """#161 Phase 2: map each Bazarr instance id to the SINGLE Sonarr / Radarr
    instance that owns its episode / movie wanted items. A Bazarr fronts one
    Sonarr + one Radarr; prefer an explicit (non-"") binding so a movie-only
    library (sonarr_id="") that shares a Bazarr with a TV library does not steal
    episodes into the default Sonarr (and vice-versa for movies). An unmapped
    Bazarr id resolves to "" (instance 0) at routing time."""
    bz_to_sonarr: dict[str, str] = {}
    bz_to_radarr: dict[str, str] = {}
    for lib in libraries:
        if lib.bazarr_id not in bz_to_sonarr or (lib.sonarr_id and not bz_to_sonarr[lib.bazarr_id]):
            bz_to_sonarr[lib.bazarr_id] = lib.sonarr_id
        if lib.bazarr_id not in bz_to_radarr or (lib.radarr_id and not bz_to_radarr[lib.bazarr_id]):
            bz_to_radarr[lib.bazarr_id] = lib.radarr_id
    return bz_to_sonarr, bz_to_radarr


def _route_wanted(
    wanted: list[dict], bz_to_arr: dict[str, str], valid_ids: set[str], inst_id: str
) -> list[dict]:
    """Wanted items (tagged `_bazarr_instance`) that THIS arr instance owns.
    Each item routes to EXACTLY ONE instance: the one its Bazarr maps to, or
    instance 0 ("") when the mapping is missing or points at an unknown id — so
    a stale/dangling binding degrades to instance 0 instead of dropping rows or
    duplicating across instances."""
    out: list[dict] = []
    for w in wanted:
        target = bz_to_arr.get(w.get("_bazarr_instance", ""), "")
        if target not in valid_ids:
            target = ""
        if target == inst_id:
            out.append(w)
    return out


def _bazarr_client_for_radarr(
    bazarr_clients: dict[str, Any], bz_to_radarr: dict[str, str], valid_ids: set[str], inst_id: str
) -> Any | None:
    """#684: the first configured Bazarr client that fronts THIS Radarr instance,
    by the rule _route_wanted uses (an unbound or dangling Bazarr goes to instance "")."""
    for bz_id, client in bazarr_clients.items():
        target = bz_to_radarr.get(bz_id, "")
        if target not in valid_ids:
            target = ""
        if target == inst_id and client.is_configured():
            return client
    return None


async def _resolve_sonarr_files(
    client: SonarrClient, series_ids: set, sources: dict
) -> tuple[dict[int, dict], dict[int, str]]:
    """#161 Phase 2: episodes + episode-files for the given series ids from ONE
    Sonarr instance, bounded fan-out (#286). Returns (eps_by_id, file_paths).
    Extracted from build_coverage so the per-instance loop calls it without a
    nested closure over the loop variable."""
    sonarr_eps_by_id: dict[int, dict] = {}
    ep_file_paths: dict[int, str] = {}
    if not (series_ids and client.is_configured()):
        return sonarr_eps_by_id, ep_file_paths
    # #286: cap the per-series fan-out so a large library doesn't fire hundreds
    # of simultaneous Sonarr requests (thundering herd).
    _arr_files_sem = asyncio.Semaphore(8)

    async def _one(sid: int):
        async with _arr_files_sem:
            try:
                eps, files = await asyncio.gather(
                    client.episodes(sid),
                    client.episode_files_for_series(sid),
                    return_exceptions=False,
                )
                return sid, eps, files
            except IntegrationError as e:
                log.debug("sonarr episode lookup failed for series %s: %s", sid, e)
                return sid, [], []

    results = await asyncio.gather(*[_one(sid) for sid in series_ids])
    for sid, eps, files in results:
        for ep in eps:
            if isinstance(ep, dict) and "id" in ep:
                sonarr_eps_by_id[ep["id"]] = ep
        for f in files:
            if isinstance(f, dict) and "id" in f and f.get("path"):
                ep_file_paths[f["id"]] = f["path"]
    sources["sonarr_files"] = {"ok": True, "series": len(series_ids), "files": len(ep_file_paths)}
    return sonarr_eps_by_id, ep_file_paths


async def build_coverage(
    bundle: IntegrationBundle,
    *,
    use_tautulli: bool = True,
    probe_store: Any = None,  # ProbeStore | None — avoid circular import
    audio_lang_store: Any = None,  # AudioLangStore | None
    subgen_caps: Any = None,  # SubgenCapabilities | None — #79 forced-sub gate
) -> CoverageReport:
    sources: dict[str, dict] = {}
    # #79: gate the forced-only-EN partial gap on subgen's RUNTIME
    # IGNORE_FORCED_SUBTITLES. caps absent / cap off → forced-only EN rows are
    # marked forced_only_subgen_will_skip (distinct non-actionable state) rather
    # than presented as fillable gaps. caps on → they stay actionable gaps.
    ignore_forced = bool(getattr(subgen_caps, "ignore_forced_subtitles", False))
    # [#458] Same gating for image-only EN, on subgen's RUNTIME
    # IGNORE_IMAGE_SUBTITLES. Independent of the forced cap: they govern
    # different defects, and subgen defaults this one OFF.
    ignore_image = bool(getattr(subgen_caps, "ignore_image_subtitles", False))
    # [#505] The instance's global TRANSCRIBE_OR_TRANSLATE, advertised from
    # v4.29. None on anything older, which reads as unknown and gates nothing.
    subgen_task = getattr(subgen_caps, "transcribe_or_translate", None)
    # [#633] Per-file transcribe/translate. None unless the setting is on AND the
    # connected subgen advertises what it needs; None leaves every gate as it was.
    from .per_file_task import active_config as _active_per_file_config

    per_file_cfg = _active_per_file_config(
        settings.per_file_task_enabled, settings.per_file_task_wanted, subgen_caps
    )
    per_file_forced = None  # built below, off-loop, once the probe entries are read

    # ── Bazarr: fan out across ALL instances; each wanted item is tagged with
    #    its source instance id (_bazarr_instance) for routing (#161 Phase 2).
    #    Single-instance: exactly one "" instance → unchanged behaviour.
    bz_eps, bz_movs = await _fetch_bazarr_all(bundle, sources)

    # #161 Phase 2 routing: each Bazarr instance maps to the single Sonarr /
    # Radarr instance that owns its wanted items (see _bazarr_routing). lib0
    # ("") yields ""→"" so single-stack is unchanged; an unmapped/dangling
    # Bazarr id degrades to instance 0 in _route_wanted (never dropped / dup'd).
    bz_to_sonarr, bz_to_radarr = _bazarr_routing(settings.libraries)
    sonarr_ids = list(bundle._clients["sonarr"])
    radarr_ids = list(bundle._clients["radarr"])
    _sonarr_id_set = set(sonarr_ids)
    _radarr_id_set = set(radarr_ids)

    # Per-instance arr fetches (series/tags/missing/recent[/calendar]), fanned
    # out across instances. Single-instance issues exactly the same calls as
    # before and writes the same `sources` entries. Each instance is isolated:
    # a fetch blowing up (even a non-IntegrationError) degrades THAT instance to
    # empty data instead of sinking the whole build (per-instance isolation is
    # the point of the fan-out).
    # #365: each fetch writes into a PER-INSTANCE scratch dict so health can be
    # rolled up under sources[svc]["instances"] instead of N instances clobbering
    # one flat sources[svc]. Returns (id, data_tuple, health) where health is the
    # instance's sources[svc] entry tagged with its id.
    async def _fetch_sonarr_inst(iid: str):
        client = bundle._clients["sonarr"][iid]
        inst_src: dict = {}
        try:
            data = await asyncio.gather(
                _fetch_arr("sonarr", client, inst_src, "series"),
                _fetch_arr_tags("sonarr", client, inst_src),
                _fetch_wanted_missing("sonarr", client, inst_src),
                _fetch_recent_imports("sonarr", client, inst_src),
                _fetch_calendar_upcoming(client, inst_src),
            )
        except Exception as e:  # noqa: BLE001 — isolate a bad instance, never sink the fleet
            log.warning("sonarr instance %r fetch failed: %s", iid, e)
            data = ([], {}, set(), {}, set())
        return iid, data, {"id": iid, **inst_src.get("sonarr", {})}

    async def _fetch_radarr_inst(iid: str):
        client = bundle._clients["radarr"][iid]
        inst_src: dict = {}
        try:
            data = await asyncio.gather(
                _fetch_arr("radarr", client, inst_src, "movies"),
                _fetch_arr_tags("radarr", client, inst_src),
                _fetch_wanted_missing("radarr", client, inst_src),
                _fetch_recent_imports("radarr", client, inst_src),
            )
        except Exception as e:  # noqa: BLE001 — isolate a bad instance, never sink the fleet
            log.warning("radarr instance %r fetch failed: %s", iid, e)
            data = ([], {}, set(), {})
        return iid, data, {"id": iid, **inst_src.get("radarr", {})}

    # v1.1-E: NOW PLAYING via Tautulli get_activity (singleton, fired in parallel).
    tautulli_activity_task = (
        asyncio.create_task(_fetch_tautulli_activity(bundle.tautulli, sources)) if use_tautulli else None
    )
    tautulli_task = asyncio.create_task(_fetch_tautulli(bundle.tautulli, sources)) if use_tautulli else None

    # iid -> (series, tags, missing_ids, recent_ids, airing_ids) / (movies, ...)
    _sonarr_fetched = await asyncio.gather(*[_fetch_sonarr_inst(i) for i in sonarr_ids])
    _radarr_fetched = await asyncio.gather(*[_fetch_radarr_inst(i) for i in radarr_ids])
    sonarr_data = {iid: data for iid, data, _h in _sonarr_fetched}
    radarr_data = {iid: data for iid, data, _h in _radarr_fetched}
    # #365: per-instance health rolled up to a back-compat top level + instances[].
    sources["sonarr"] = _rollup_arr_health([h for _i, _d, h in _sonarr_fetched])
    sources["radarr"] = _rollup_arr_health([h for _i, _d, h in _radarr_fetched])
    history = await tautulli_task if tautulli_task else []
    activity = (
        await tautulli_activity_task
        if tautulli_activity_task
        else {"now_playing_titles": set(), "transcoding_titles": set()}
    )

    # #12: per-show selected audio language from Plex (opt-in, funnel L2.6,
    # below Tautulli-live). Show-level signal → episodes only. Best-effort:
    # never breaks the build. Cached on the Plex client across builds.
    plex_audio_hints: dict[str, str] = {}
    if settings.plex_audio_hints and bundle.plex.is_configured():
        ep_titles = {(w.get("seriesTitle") or "") for w in bz_eps}
        plex_audio_hints = await _fetch_plex_audio_hints(bundle.plex, ep_titles, sources)

    tt_signals = _tautulli_signals(history) if history else {}

    # Probe-cache index: { series_canonical_prefix → [(file_canonical, ProbeResult)] }
    # Pre-build once so per-row lookup is O(files-under-this-series) not O(total-cache).
    probe_by_series_prefix: dict[str, list[tuple[str, Any]]] = {}
    if probe_store is not None:
        sources["probe_cache"] = {"ok": True, "entries": 0}
        # PERF (#308-class loop stall): this was all_paths() + get(path) PER path
        # — thousands of synchronous SQLite round-trips on the event loop, which
        # stalled it >0.5s on a large library and transiently flapped the Bazarr/
        # Radarr health pills (the watchdog reads time out while the loop is
        # blocked). all_entries() returns the identical hydrated ProbeResults in a
        # SINGLE query; run it (query + JSON hydration) off-loop in a worker.
        entries = await asyncio.to_thread(probe_store.all_entries)
        if per_file_cfg is not None:
            # Only files with audio tracks can reach the per-file gate (it needs
            # CoverageItem.audio_tracks, which comes from these same entries).
            per_file_forced = await asyncio.to_thread(
                _per_file_forced_map,
                audio_lang_store,
                subgen_caps,
                [e.canonical_path for e in entries if getattr(e, "audio", None)],
            )
        for entry in entries:
            path = entry.canonical_path
            sources["probe_cache"]["entries"] += 1
            # Index under all ancestor prefixes so a single all-series cache scan
            # finds matches for any series-level Bazarr row.
            parts = path.split("/")
            for i in range(2, len(parts)):  # skip top-level (TV/Movies)
                prefix = "/".join(parts[:i])
                probe_by_series_prefix.setdefault(prefix, []).append((path, entry))

    # Probe-FAILURE index (same prefix scheme). Rows whose file is recorded
    # as a probe failure get tagged probe_failed rather than appearing as an
    # un-flagged gap that subgen would then skip.
    probe_failed_by_prefix: dict[str, list[str]] = {}
    if probe_store is not None:
        failed = await asyncio.to_thread(probe_store.failed_paths)
        if failed and "probe_cache" in sources:
            sources["probe_cache"]["failures"] = len(failed)
        for path in failed:
            parts = path.split("/")
            for i in range(2, len(parts)):
                prefix = "/".join(parts[:i])
                probe_failed_by_prefix.setdefault(prefix, []).append(path)

    # #69 + #90 reconciled: build the intent-aware verification lookup (series-
    # intent prefix fallback so NEW episodes of a declared-language series
    # auto-resolve as verified during this build), THEN split by source so each
    # verification reaches the right classifier layer:
    #   - user/plex/series-intent → user_verifications (Layer 0; user ground
    #     truth, drives Sonarr-propagation + "awaiting sync"). Stays a
    #     _SeriesIntentLookup so the series-intent prefix fallback survives the
    #     split (intents are always user-sourced, never machine).
    #   - whisper/auto machine detect (#90) → whisper_verifications (Layer 1;
    #     overrides tags + flags mismatch, NOT user-propagation). Per-file only —
    #     machine detection never declares a series intent.
    # Splitting avoids the user layer (which runs first) grabbing a whisper row
    # and conflating machine detection with user action.
    # #626: three synchronous SQLite reads — build the lookup in a worker so a
    # large library's verifications don't stall the event loop. The None path
    # needs no store read and so takes no thread hop.
    if audio_lang_store is not None:
        user_verifications, verification_sources = await asyncio.to_thread(
            _build_verification_lookup, audio_lang_store
        )
    else:
        user_verifications, verification_sources = {}, {}

    def _is_machine(p: str) -> bool:
        s = (verification_sources.get(p) or "").lower()
        return "whisper" in s or "auto" in s

    # Machine rows are per-file entries in the lookup's base dict; pull them into
    # a plain dict, then drop them from the user lookup (its series-intent
    # fallback stays intact since intents are never machine-sourced).
    whisper_verifications: dict[str, str] = {p: l for p, l in user_verifications.items() if _is_machine(p)}
    for _p in whisper_verifications:
        user_verifications.pop(_p, None)

    # #161 Phase 2: assemble rows PER arr instance, then merge. Four ordered
    # accumulators reproduce the historical single-list order exactly
    # ([episodes, movies, bazarr-blind, radarr-blind]) so single-instance output
    # is byte-identical; multi-instance concatenates each instance's rows.
    ep_rows: list[CoverageItem] = []
    movie_rows: list[CoverageItem] = []
    sonarr_blind_rows: list[CoverageItem] = []
    radarr_blind_rows: list[CoverageItem] = []

    # Per-series srt index cache (path-keyed) shared across instances so a dir
    # is only walked once.
    series_srt_index: dict[str, list[str]] = {}
    # [#594] filled from the SAME walk as series_srt_index — never a second rglob.
    series_image_index: dict[str, list[str]] = {}

    # ───────────── Episodes: one assembly per Sonarr instance ─────────────
    for _sonarr_inst in sonarr_ids:
        sonarr_client = bundle._clients["sonarr"][_sonarr_inst]
        (
            sonarr_series,
            sonarr_tags,
            sonarr_missing_ids,
            sonarr_recent_ids,
            airing_soon_ids,
        ) = sonarr_data[_sonarr_inst]
        sonarr_by_id = {s["id"]: s for s in sonarr_series if isinstance(s, dict) and "id" in s}
        bz_eps_i = _route_wanted(bz_eps, bz_to_sonarr, _sonarr_id_set, _sonarr_inst)

        # #104: pre-scan this instance's wanted-episode series dirs in parallel
        # (bounded) up front so the loop below just reads from the index.
        _ep_canonical_dirs = [
            strip_arr_prefix(sonarr_by_id.get(w.get("sonarrSeriesId"), {}).get("path")) for w in bz_eps_i
        ]
        _combined = await _build_sidecar_index_parallel(_ep_canonical_dirs)
        series_srt_index.update({d: v[0] for d, v in _combined.items()})
        series_image_index.update({d: v[1] for d, v in _combined.items()})

        # Authoritative file-path resolution via THIS Sonarr (episode +
        # episodefile per series with wanted eps). Replaces fragile S<NN>E<NN>
        # filename matching — catches Part.N / Episode_NN naming (Stanley H).
        wanted_series_ids = {w.get("sonarrSeriesId") for w in bz_eps_i if w.get("sonarrSeriesId")}
        sonarr_eps_by_id, ep_file_paths = await _resolve_sonarr_files(
            sonarr_client, wanted_series_ids, sources
        )

        # Episodes (Bazarr → Sonarr enrichment via sonarrSeriesId)
        inst_ep_rows: list[CoverageItem] = []
        for w in bz_eps_i:
            sonarr_id = w.get("sonarrSeriesId")
            s = sonarr_by_id.get(sonarr_id, {})
            canonical = strip_arr_prefix(s.get("path"))
            if canonical and canonical not in series_srt_index:
                # #104: defensive inline fallback (pre-scan above normally
                # covers this); offloaded so it never blocks the loop (#228).
                _s, _i = await asyncio.to_thread(_scan_sidecars_recursive, canonical)
                series_srt_index[canonical] = _s
                series_image_index[canonical] = _i
            srt_paths = series_srt_index.get(canonical or "", [])
            image_paths = series_image_index.get(canonical or "", [])
            # [#594] narrow the series-wide pairs to THIS episode's file
            ep_image_pairs = _episode_image_pairs(
                sonarr_episode_id=w.get("sonarrEpisodeId"),
                ep_file_paths=ep_file_paths,
                sonarr_eps_by_id=sonarr_eps_by_id,
                series_image_paths=image_paths,
                episode_number=w.get("episode_number"),
            )
            missing_codes = [
                ms.get("code2") or ms.get("name") or "?" for ms in (w.get("missing_subtitles") or [])
            ]
            has_srt, srts = _stale_for_episode(
                sonarr_episode_id=w.get("sonarrEpisodeId"),
                ep_file_paths=ep_file_paths,
                sonarr_eps_by_id=sonarr_eps_by_id,
                series_srt_paths=srt_paths,
                episode_number=w.get("episode_number"),
                missing_subs=missing_codes,
            )
            item = CoverageItem(
                media_type="episode",
                title=w.get("seriesTitle") or s.get("title") or "(unknown)",
                episode_title=w.get("episodeTitle"),
                episode_number=w.get("episode_number"),
                original_language=(s.get("originalLanguage") or {}).get("name"),
                monitored=s.get("monitored"),
                tags=_tags_for(s, sonarr_tags),
                canonical_path=canonical,
                has_sub_on_disk=has_srt,
                sub_files_seen=srts,
                image_subs_on_disk=ep_image_pairs,
                bazarr_sonarr_id=sonarr_id,
                bazarr_episode_id=w.get("sonarrEpisodeId"),
                bazarr_wanted=True,
                missing_subtitles=[
                    ms.get("code2") or ms.get("name") or "?" for ms in (w.get("missing_subtitles") or [])
                ],
            )
            # v1.1-B: Sonarr knows this episode has no file yet.
            if item.bazarr_episode_id and item.bazarr_episode_id in sonarr_missing_ids:
                item.pending_download = True
            # Folder-row fix: attach the actual episode-file path Sonarr already
            # resolved. canonical_path stays the series folder (the probe-match
            # search prefix); file_canonical_path is the real file so the row
            # isn't a dead folder-path and eager-probe can target it. Only set
            # when Sonarr has a file — fileless episodes stay pending_download.
            if not item.file_canonical_path:
                item.file_canonical_path = _episode_file_canonical(
                    item.bazarr_episode_id,
                    ep_file_paths,
                    sonarr_eps_by_id,
                )
            _attach_probe_episode(
                item,
                probe_by_series_prefix,
                tautulli_hints=activity.get("audio_lang_hints") or {},
                user_verifications=user_verifications,
                failed_idx=probe_failed_by_prefix,
                plex_hints=plex_audio_hints,
                whisper_verifications=whisper_verifications,
            )
            _score(
                item,
                tt_signals,
                now_playing_titles=activity["now_playing_titles"],
                transcoding_titles=activity["transcoding_titles"],
                just_imported_eps=sonarr_recent_ids,
                airing_soon_eps=airing_soon_ids,
                ignore_forced_subtitles=ignore_forced,
                ignore_image_subtitles=ignore_image,
                subgen_output_task=subgen_task,
                per_file_task=per_file_cfg,
                per_file_forced=per_file_forced,
            )
            inst_ep_rows.append(item)

        # v1.1.1 #219 — Bazarr-blind defense for THIS Sonarr instance. Dedup is
        # scoped to this instance's episode rows so a raw episode id shared
        # across instances doesn't cross-suppress (#161 collision).
        if sonarr_client.is_configured():
            sonarr_blind_rows.extend(
                await _add_bazarr_blind_synthetic_rows(
                    sonarr_client,
                    sonarr_series,
                    inst_ep_rows,
                    already_fetched_series_ids=wanted_series_ids,
                    sonarr_eps_by_id=sonarr_eps_by_id,
                    ep_file_paths=ep_file_paths,
                    series_srt_index=series_srt_index,
                    series_image_index=series_image_index,
                    sonarr_tags=sonarr_tags,
                    sonarr_missing_ids=sonarr_missing_ids,
                    sonarr_recent_ids=sonarr_recent_ids,
                    airing_soon_ids=airing_soon_ids,
                    activity=activity,
                    tt_signals=tt_signals,
                    probe_by_series_prefix=probe_by_series_prefix,
                    failed_idx=probe_failed_by_prefix,
                    user_verifications=user_verifications,
                    whisper_verifications=whisper_verifications,
                    sources=sources,
                    plex_hints=plex_audio_hints,
                    ignore_forced_subtitles=ignore_forced,
                    ignore_image_subtitles=ignore_image,
                    subgen_output_task=subgen_task,
                    per_file_task=per_file_cfg,
                    per_file_forced=per_file_forced,
                )
            )
        ep_rows.extend(inst_ep_rows)

    # ───────────── Movies: one assembly per Radarr instance ─────────────
    for _radarr_inst in radarr_ids:
        radarr_client = bundle._clients["radarr"][_radarr_inst]
        radarr_movies, radarr_tags, radarr_missing_ids, radarr_recent_ids = radarr_data[_radarr_inst]
        radarr_by_id = {m["id"]: m for m in radarr_movies if isinstance(m, dict) and "id" in m}
        bz_movs_i = _route_wanted(bz_movs, bz_to_radarr, _radarr_id_set, _radarr_inst)

        # Movies (Bazarr → Radarr enrichment via radarrId — Bazarr's wanted-movie
        # rows carry a radarrId field; use it directly to avoid title-collision
        # (last-writer-wins on same-titled remakes / reboots).
        inst_movie_rows: list[CoverageItem] = []
        for w in bz_movs_i:
            title = w.get("title") or w.get("movieTitle") or ""
            m = radarr_by_id.get(w.get("radarrId"), {})
            canonical = strip_arr_prefix(m.get("path"))
            # Resolve the actual movie FILE (not just the folder) so an unprobed
            # movie can be eager-probed — _attach_probe_movie only fills this in
            # when a probe already exists, leaving unprobed wanted movies stuck
            # in Analyzing forever (same parity gap the blind-defense pass fixes).
            _movie_file_canonical = strip_arr_prefix((m.get("movieFile") or {}).get("path"))
            # #228: iterdir on each movie folder blocks the event loop. Shallow
            # scan (one level deep), threaded so the cumulative cost stays off-loop.
            if canonical:
                has_srt, srts = await asyncio.to_thread(_scan_for_srt, canonical)
                # [#594] Same folder, same thread hop: complete .idx/.sub pairs.
                image_pairs = await asyncio.to_thread(_scan_for_image_pairs, canonical)
            else:
                has_srt, srts = False, []
                image_pairs = []
            item = CoverageItem(
                media_type="movie",
                title=title,
                original_language=(m.get("originalLanguage") or {}).get("name"),
                monitored=m.get("monitored"),
                tags=_tags_for(m, radarr_tags),
                canonical_path=canonical,
                file_canonical_path=_movie_file_canonical,
                has_sub_on_disk=has_srt,
                sub_files_seen=srts,
                image_subs_on_disk=image_pairs,
                bazarr_radarr_id=m.get("id"),
                bazarr_wanted=True,
                missing_subtitles=[
                    ms.get("code2") or ms.get("name") or "?" for ms in (w.get("missing_subtitles") or [])
                ],
            )
            if item.bazarr_radarr_id and item.bazarr_radarr_id in radarr_missing_ids:
                item.pending_download = True
            _attach_probe_movie(
                item,
                probe_by_series_prefix,
                tautulli_hints=activity.get("audio_lang_hints") or {},
                user_verifications=user_verifications,
                failed_idx=probe_failed_by_prefix,
                plex_hints=plex_audio_hints,
                whisper_verifications=whisper_verifications,
            )
            _score(
                item,
                tt_signals,
                now_playing_titles=activity["now_playing_titles"],
                transcoding_titles=activity["transcoding_titles"],
                just_imported_movies=radarr_recent_ids,
                ignore_forced_subtitles=ignore_forced,
                ignore_image_subtitles=ignore_image,
                subgen_output_task=subgen_task,
                per_file_task=per_file_cfg,
                per_file_forced=per_file_forced,
            )
            inst_movie_rows.append(item)

        # Radarr movie-coverage pass for THIS Radarr instance (dedup scoped to
        # this instance's movie rows). Movies otherwise appear ONLY via Bazarr's
        # monitored-wanted list, so an unmonitored-in-Bazarr movie missing a sub
        # was invisible — this surfaces every Radarr movie with a file missing
        # English coverage, carrying `monitored` for the Coverage chip filter.
        _bz_for_movies = _bazarr_client_for_radarr(
            bundle._clients["bazarr"], bz_to_radarr, _radarr_id_set, _radarr_inst
        )
        if radarr_client.is_configured():
            radarr_blind_rows.extend(
                await _add_radarr_blind_movie_rows(
                    radarr_movies,
                    inst_movie_rows,
                    radarr_tags=radarr_tags,
                    radarr_missing_ids=radarr_missing_ids,
                    radarr_recent_ids=radarr_recent_ids,
                    activity=activity,
                    tt_signals=tt_signals,
                    probe_by_series_prefix=probe_by_series_prefix,
                    failed_idx=probe_failed_by_prefix,
                    user_verifications=user_verifications,
                    whisper_verifications=whisper_verifications,
                    plex_hints=plex_audio_hints,
                    sources=sources,
                    ignore_forced_subtitles=ignore_forced,
                    ignore_image_subtitles=ignore_image,
                    subgen_output_task=subgen_task,
                    per_file_task=per_file_cfg,
                    per_file_forced=per_file_forced,
                    bazarr_movies=_bz_for_movies.movies_by_radarr_ids if _bz_for_movies is not None else None,
                )
            )
        movie_rows.extend(inst_movie_rows)

    # Merge in the canonical order (episodes, movies, then the two blind passes)
    # so single-instance row ordering — and thus the score-tie-break in the
    # final sort — is unchanged from the pre-#161 single global pass.
    items = ep_rows + movie_rows + sonarr_blind_rows + radarr_blind_rows

    _disqualify_unsupported(items)
    _refine_audio_sources(items, verification_sources)
    # #626: the post-pass store reads are synchronous SQLite queries; fetch all
    # of them in ONE worker thread (each read keeps its own fallback there) so
    # the event loop is never blocked. Application order below is unchanged.
    if audio_lang_store is not None:
        (
            _multi_map,
            _carried_lookup,
            mixed_dismissed,
            tm_dismissed,
            ignored_titles,
        ) = await asyncio.to_thread(_read_post_pass_lookups, audio_lang_store)
    else:
        _multi_map, _carried_lookup = None, None
        mixed_dismissed, tm_dismissed, ignored_titles = set(), set(), set()
    # #357: surface confident-multilingual files (>=2 stored lang_codes) and
    # suppress their false suspect flag. After _refine so 'multilingual' wins.
    _apply_multilingual_verifications(items, _multi_map)
    try:
        _annotate_carried_verdicts(items, _carried_lookup)
    except Exception:  # noqa: BLE001 — a note must never block the build
        log.warning("carried-verdict lookup failed; skipping notes this build", exc_info=True)
    # #140: mis-grouped-series detection runs LAST — it reads the final
    # (refined) audio_source per episode. Dismissed series are read from the
    # store so known-legit multilingual shows stay quiet across walks.
    flagged = _flag_mixed_language_series(items, dismissed_series=mixed_dismissed)
    if flagged:
        sources.setdefault("coverage", {})["mixed_language_series"] = flagged
    # #159: clear the default-track mismatch flag for files the user dismissed
    # (e.g. an intentional dub default). Detection runs in _attach_probe_*; the
    # dismissal lives in the store and is applied centrally here.
    if tm_dismissed:
        for it in items:
            if it.default_track_mismatch and it.file_canonical_path in tm_dismissed:
                it.default_track_mismatch = False
    # #316: drop rows for user-ignored titles (a movie file, or a series prefix)
    # so they leave gaps / Review and stop feeding the auto-queue. A deliberate
    # exclude — aftercare still audits any subs that exist (it reads sub files,
    # not these rows).
    if ignored_titles:
        items, n_ignored = _drop_ignored_titles(items, ignored_titles)
        if n_ignored:
            sources.setdefault("coverage", {})["ignored_titles"] = n_ignored
    items.sort(key=lambda i: i.score, reverse=True)
    return CoverageReport(generated_at=time.time(), sources=sources, items=items)


# v1.1.1 #219 — Bazarr-blind defense pass.
async def _add_bazarr_blind_synthetic_rows(
    sonarr_client: SonarrClient,
    sonarr_series: list[dict],
    existing_items: list[CoverageItem],
    *,
    already_fetched_series_ids: set[int],
    sonarr_eps_by_id: dict[int, dict],
    ep_file_paths: dict[int, str],
    series_srt_index: dict[str, list[str]],
    series_image_index: dict[str, list[str]],  # [#594] same walk, image pairs
    sonarr_tags: dict[int, str],
    sonarr_missing_ids: set[int],
    sonarr_recent_ids: dict[int, float],  # id→import_ts (#117)
    airing_soon_ids: set[int],
    activity: dict,
    tt_signals: dict,
    probe_by_series_prefix: dict[str, list[tuple[str, Any]]],
    failed_idx: dict[str, list] | None = None,
    user_verifications: dict[str, str],
    whisper_verifications: dict[str, str] | None = None,
    sources: dict,
    plex_hints: dict[str, str] | None = None,
    ignore_forced_subtitles: bool = False,
    ignore_image_subtitles: bool = False,
    # [#505] forwarded to _score so synthetic rows are gated too.
    subgen_output_task: str | None = None,
    per_file_task: Any = None,
    per_file_forced: Any = None,
) -> list[CoverageItem]:
    """Build synthetic CoverageItem rows for episodes Bazarr can't see —
    foreign-language series where the file metadata lies and Bazarr's
    "audio matches subs" heuristic silently excludes them from wanted.

    Returns updated items list. Mutates `sources` to record the pass."""
    # Filter to series whose originalLanguage is set + not English.
    foreign_series = []
    for s in sonarr_series:
        if not isinstance(s, dict):
            continue
        lang = (s.get("originalLanguage") or {}).get("name") or ""
        if lang and lang.strip().lower() not in ("english", ""):
            foreign_series.append(s)
    if not foreign_series:
        sources["bazarr_blind_defense"] = {
            "ok": True,
            "foreign_series": 0,
            "synthetic_rows": 0,
            "note": "no foreign-language series in Sonarr — pass skipped",
        }
        return []

    # Fetch episodes + files for foreign series we haven't already loaded
    # (Bazarr-wanted iteration may have pre-fetched some).
    foreign_sids_to_fetch = [
        s["id"] for s in foreign_series if s.get("id") and s["id"] not in already_fetched_series_ids
    ]
    if foreign_sids_to_fetch:
        # #286: cap the fan-out (same thundering-herd guard as the wanted path).
        _arr_files_sem = asyncio.Semaphore(8)

        async def _fetch(sid: int):
            async with _arr_files_sem:
                try:
                    eps, files = await asyncio.gather(
                        sonarr_client.episodes(sid),
                        sonarr_client.episode_files_for_series(sid),
                    )
                    return sid, eps, files
                except IntegrationError as e:
                    log.debug("bazarr-blind sonarr fetch failed for %s: %s", sid, e)
                    return sid, [], []

        for sid, eps, files in await asyncio.gather(*[_fetch(sid) for sid in foreign_sids_to_fetch]):
            for ep in eps:
                if isinstance(ep, dict) and "id" in ep:
                    sonarr_eps_by_id[ep["id"]] = ep
            for f in files:
                if isinstance(f, dict) and "id" in f and f.get("path"):
                    ep_file_paths[f["id"]] = f["path"]

    # Build dedup sets from existing items so we don't double-render rows
    # that already came from Bazarr wanted or other sources.
    new_rows: list[CoverageItem] = []
    seen_ep_ids: set[int] = {it.bazarr_episode_id for it in existing_items if it.bazarr_episode_id}
    seen_files: set[str] = {it.file_canonical_path for it in existing_items if it.file_canonical_path}

    # #93 perf: pre-group episodes by series id ONCE. The previous inner
    # loop scanned ALL of sonarr_eps_by_id for every foreign series — an
    # O(series × all-episodes) nested loop that, on a large foreign library
    # (~668 series × thousands of episodes), blocked the event loop for
    # 15-20s mid-refresh (the coverage-refresh freeze). Grouping makes it
    # O(episodes); behaviour is identical (same eps matched per series).
    eps_by_series_id: dict[Any, list[tuple[int, dict]]] = {}
    for _eid, _ep in sonarr_eps_by_id.items():
        eps_by_series_id.setdefault(_ep.get("seriesId"), []).append((_eid, _ep))

    # #104: pre-scan all foreign-series dirs not already in the index, in
    # parallel (bounded), before the loop. This is the ~668-series fan-out
    # that previously ran strictly one-at-a-time.
    _foreign_dirs = [
        c
        for c in (strip_arr_prefix(s.get("path")) for s in foreign_series)
        if c and c not in series_srt_index
    ]
    _foreign_combined = await _build_sidecar_index_parallel(_foreign_dirs)
    series_srt_index.update({d: v[0] for d, v in _foreign_combined.items()})
    series_image_index.update({d: v[1] for d, v in _foreign_combined.items()})

    synthetic_added = 0
    for s in foreign_series:
        sid = s.get("id")
        series_canonical = strip_arr_prefix(s.get("path"))
        if series_canonical and series_canonical not in series_srt_index:
            # #104: defensive inline fallback (pre-scan above normally
            # covers this). Offloaded so it never blocks the loop (#228).
            series_srt_index[series_canonical] = await asyncio.to_thread(
                _scan_for_srt_recursive, series_canonical
            )
        srt_paths = series_srt_index.get(series_canonical or "", [])
        # Iterate this series's episodes. We already collected sonarr_eps_by_id
        # for the wanted_series_ids set + foreign extras above.
        for ep_id, ep in eps_by_series_id.get(sid, []):
            if not ep.get("hasFile"):
                continue
            ep_file_id = ep.get("episodeFileId")
            if not ep_file_id:
                continue
            arr_file_path = ep_file_paths.get(ep_file_id)
            if not arr_file_path:
                continue
            file_canonical = strip_arr_prefix(arr_file_path)
            if not file_canonical:
                continue
            if ep_id in seen_ep_ids or file_canonical in seen_files:
                continue
            # Does this file already have an English sidecar sub on disk?
            # We use the existing per-series recursive srt index — any srt
            # whose basename matches this file's stem and includes 'en' / 'eng'
            # in the lang code counts. This is intentionally conservative;
            # files with NO srt or only non-EN srt qualify as bazarr-blind.
            file_stem = file_canonical.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            has_en_sidecar = any(_is_en_sidecar_for(srt_path, file_stem) for srt_path in srt_paths)
            if has_en_sidecar:
                continue
            # Build a tentative synthetic row + run the existing audio
            # classifier on it. The classifier reuses the same logic the
            # main coverage pipeline does (audio_langs vs originalLanguage
            # + Tautulli hints + user overrides), so we get consistent
            # judgement. AFTER classification, only keep the row if the
            # classifier judged it suspect — that's the actual bazarr-blind
            # signature. Honestly-tagged foreign audio (e.g. ger on a
            # German show) fails the suspect check and the row is dropped,
            # avoiding the false positives we saw on Ingo Thiel.
            item = CoverageItem(
                media_type="episode",
                title=s.get("title") or "(unknown)",
                episode_title=ep.get("title"),
                # Bazarr-format "1x3" so _episode_filename_pattern can
                # parse it and find the probe entry for this episode's
                # file. (The to_dict layer renders S01E02 in the UI.)
                episode_number=(
                    f"{ep.get('seasonNumber')}x{ep.get('episodeNumber')}"
                    if ep.get("seasonNumber") is not None and ep.get("episodeNumber") is not None
                    else None
                ),
                original_language=(s.get("originalLanguage") or {}).get("name"),
                monitored=s.get("monitored"),
                tags=_tags_for(s, sonarr_tags),
                canonical_path=series_canonical,
                file_canonical_path=file_canonical,
                has_sub_on_disk=False,  # we just confirmed no EN sidecar
                sub_files_seen=[],
                # [#594] ...but an image pair may still be sitting there, and it
                # is exactly what explains a row that otherwise looks empty.
                image_subs_on_disk=_sidecars_for_file(
                    series_image_index.get(series_canonical or "", []), file_canonical
                ),
                bazarr_sonarr_id=sid,
                bazarr_episode_id=ep_id,
                missing_subtitles=["en"],  # treat as needing English
                # Suspect flags get set AFTER _classify_audio_label below
                # has the chance to inspect audio_langs from the probe.
                # Setting them upfront would bias every foreign-language
                # episode into the bazarr-blind bucket regardless of
                # whether its metadata is actually lying.
            )
            # Run the normal probe + classifier passes. _classify_audio_label
            # sets audio_label_suspect=True ONLY when audio metadata
            # actually looks mislabeled (claims English / und on a foreign
            # show). If the audio is honestly tagged foreign, suspect
            # stays False — and we drop the synthetic row entirely. Those
            # rows are regular foreign-language coverage scenarios Bazarr
            # can handle on its own; they don't need our special chip.
            _attach_probe_episode(
                item,
                probe_by_series_prefix,
                tautulli_hints=activity.get("audio_lang_hints") or {},
                user_verifications=user_verifications,
                failed_idx=failed_idx,
                plex_hints=plex_hints,
                whisper_verifications=whisper_verifications,
            )
            # Bazarr-blind requires positive evidence the file is not
            # what Bazarr thinks it is. Two ways to get there:
            #   (a) classifier set suspect=True — audio claims English
            #       on a foreign series (the unverified mislabel case)
            #   (b) user verified the file as a foreign language but
            #       file metadata STILL says English on disk — Bazarr
            #       can't read user verifications, only file metadata,
            #       so Bazarr is STILL blind even though we now know
            #       the truth. Keep surfacing so the user knows the gap
            #       still exists at the Bazarr level.
            user_lang = user_verifications.get(file_canonical) if user_verifications else None
            user_confirmed_foreign = user_lang and user_lang.strip().lower() not in ("", "en", "eng")
            if not item.audio_label_suspect and not user_confirmed_foreign:
                continue
            # Earned the suspect signal — mark it explicitly + add the
            # upstream-fix note that's specific to this defense.
            item.bazarr_blind = True
            item.audio_label_notes.append(
                f"Bazarr-blind: Sonarr originalLanguage="
                f"{(s.get('originalLanguage') or {}).get('name')!r}. "
                "Fix at source by editing the series Language Profile in Sonarr."
            )
            _score(
                item,
                tt_signals,
                now_playing_titles=activity["now_playing_titles"],
                transcoding_titles=activity["transcoding_titles"],
                just_imported_eps=sonarr_recent_ids,
                airing_soon_eps=airing_soon_ids,
                ignore_forced_subtitles=ignore_forced_subtitles,
                ignore_image_subtitles=ignore_image_subtitles,
                subgen_output_task=subgen_output_task,
                per_file_task=per_file_task,
                per_file_forced=per_file_forced,
            )
            new_rows.append(item)
            seen_ep_ids.add(ep_id)
            seen_files.add(file_canonical)
            synthetic_added += 1

    sources["bazarr_blind_defense"] = {
        "ok": True,
        "foreign_series": len(foreign_series),
        "synthetic_rows": synthetic_added,
    }
    log.info(
        "bazarr-blind defense: added %d synthetic rows across %d foreign-language series",
        synthetic_added,
        len(foreign_series),
    )
    return new_rows


async def _add_radarr_blind_movie_rows(
    radarr_movies: list[dict],
    existing_items: list[CoverageItem],
    *,
    radarr_tags: dict[int, str],
    radarr_missing_ids: set[int],
    radarr_recent_ids: dict[int, float],
    activity: dict,
    tt_signals: dict,
    probe_by_series_prefix: dict[str, list],
    failed_idx: dict[str, list],
    user_verifications: dict[str, str],
    whisper_verifications: dict[str, str],
    plex_hints: dict[str, str],
    sources: dict,
    ignore_forced_subtitles: bool,
    ignore_image_subtitles: bool,
    # [#505] forwarded to _score so blind movie rows are gated too.
    subgen_output_task: str | None = None,
    per_file_task: Any = None,
    per_file_forced: Any = None,
    bazarr_movies: Callable[[list[int]], Awaitable[list[dict]]] | None = None,
) -> list[CoverageItem]:
    """Surface Radarr movies missing English subtitle coverage.

    The movie analog of the Bazarr-blind defense, but BROADER: where the TV
    pass only keeps suspect-audio foreign episodes, this keeps any movie with
    a file that lacks an English sub (embedded or sidecar), because movies
    otherwise reach Coverage ONLY through Bazarr's monitored-wanted list — so
    an unmonitored-in-Bazarr movie missing a sub was completely invisible.

    Every row runs the SAME funnel as the wanted path: _attach_probe_movie
    (embedded detection + L1–L4 audio classify + track mismatch), the file
    path is resolved up front so the probe-gate eager-probes unprobed movies,
    and _score applies the movie signals. `monitored` rides along so the
    Coverage 'monitored' chip filters as usual.
    """
    new_rows: list[CoverageItem] = []
    seen_radarr_ids = {
        it.bazarr_radarr_id for it in existing_items if it.media_type == "movie" and it.bazarr_radarr_id
    }
    seen_files = {it.file_canonical_path for it in existing_items if it.file_canonical_path}
    added = 0
    for m in radarr_movies:
        if not isinstance(m, dict) or not m.get("hasFile"):
            continue
        rid = m.get("id")
        if rid and rid in seen_radarr_ids:
            continue
        file_path = (m.get("movieFile") or {}).get("path")
        file_canonical = strip_arr_prefix(file_path)
        if not file_canonical or file_canonical in seen_files:
            continue
        folder_canonical = strip_arr_prefix(m.get("path"))
        item = CoverageItem(
            media_type="movie",
            title=m.get("title") or "(unknown)",
            original_language=(m.get("originalLanguage") or {}).get("name"),
            monitored=m.get("monitored"),
            tags=_tags_for(m, radarr_tags),
            canonical_path=folder_canonical,
            file_canonical_path=file_canonical,  # parity: lets eager-probe ffprobe the file
            bazarr_radarr_id=rid,
            missing_subtitles=["en"],
        )
        if rid and rid in radarr_missing_ids:
            item.pending_download = True
        _attach_probe_movie(
            item,
            probe_by_series_prefix,
            tautulli_hints=activity.get("audio_lang_hints") or {},
            user_verifications=user_verifications,
            failed_idx=failed_idx,
            plex_hints=plex_hints,
            whisper_verifications=whisper_verifications,
        )
        # Drop confirmed-covered movies: an embedded English track, or an EN
        # sidecar on disk, means this is not a gap (Bazarr was right to omit
        # it). Unprobed movies are KEPT (verification_state stays "unprobed")
        # so the probe-gate + eager-probe resolve them next build, exactly
        # like TV — never silently dropped. Non-verified rows are scanned too
        # so a plain sidecar is recorded on them.
        srts: list[str] = []
        stem = file_canonical.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if item.verification_state == "verified":
            has_en = bool(item.embedded_en)
            if not has_en and folder_canonical:
                _has_srt, srts = await asyncio.to_thread(_scan_for_srt, folder_canonical)
                has_en = any(_is_en_sidecar_for(s, stem) for s in srts)
            if has_en:
                continue
        elif folder_canonical:
            _has_srt, srts = await asyncio.to_thread(_scan_for_srt, folder_canonical)
        item.sidecar_no_lang = [s for s in srts if _is_plain_sidecar_for(s, stem)]
        _score(
            item,
            tt_signals,
            now_playing_titles=activity["now_playing_titles"],
            transcoding_titles=activity["transcoding_titles"],
            just_imported_movies=radarr_recent_ids,
            ignore_forced_subtitles=ignore_forced_subtitles,
            ignore_image_subtitles=ignore_image_subtitles,
            subgen_output_task=subgen_output_task,
            per_file_task=per_file_task,
            per_file_forced=per_file_forced,
        )
        new_rows.append(item)
        seen_files.add(file_canonical)
        if rid:
            seen_radarr_ids.add(rid)
        added += 1
    via_bazarr_count = 0
    via_bazarr_error: str | None = None
    if bazarr_movies is not None:
        candidates = [
            it
            for it in new_rows
            if it.verification_state == "verified" and it.sidecar_no_lang and type(it.bazarr_radarr_id) is int
        ]
        if candidates:
            try:
                records = await bazarr_movies(sorted({it.bazarr_radarr_id for it in candidates}))
            except IntegrationError as e:
                log.warning(
                    "radarr movie-coverage: Bazarr movie lookup failed, plain .srt rows left unmarked: %s",
                    e,
                )
                via_bazarr_error = str(e)[:200]
                records = []
            by_radarr_id: dict[int, dict] = {}
            if isinstance(records, list):
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    rid = rec.get("radarrId")
                    if type(rid) is int and rid not in by_radarr_id:
                        by_radarr_id[rid] = rec

            def _read_sizes(item: CoverageItem) -> dict[str, int]:
                out: dict[str, int] = {}
                for name in item.sidecar_no_lang:
                    try:
                        out[name] = (canonical_to_fs(item.canonical_path) / name).stat().st_size
                    except (OSError, ValueError):
                        continue
                return out

            for it in candidates:
                rec = by_radarr_id.get(it.bazarr_radarr_id)
                if rec is None:
                    continue
                sizes = await asyncio.to_thread(_read_sizes, it)
                folder_name = it.canonical_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
                marked, lang = _bazarr_vouches_plain_srt(rec, it.sidecar_no_lang, folder_name, sizes)
                it.via_bazarr = marked
                it.sidecar_bazarr_lang = lang
                if marked:
                    via_bazarr_count += 1
    sources["radarr_movie_coverage"] = {
        "ok": True,
        "movies_added": added,
        "via_bazarr": via_bazarr_count,
    }
    if via_bazarr_error is not None:
        sources["radarr_movie_coverage"]["via_bazarr_error"] = via_bazarr_error
    log.info(
        "radarr movie-coverage: added %d movie rows missing English coverage (%d marked via Bazarr)",
        added,
        via_bazarr_count,
    )
    return new_rows


def _audio_metadata_looks_mislabeled(audio_langs: list[str] | None) -> bool:
    """The Bazarr-blind signature: file's audio metadata claims English
    OR is undetected, on a series Sonarr knows is foreign-language.
    `None` (no probe data) is treated as 'insufficient evidence'."""
    if audio_langs is None:
        return False
    # [#118] Normalize to ISO-639-1 so eng/en-US collapse to 'en' — otherwise a
    # region-tagged English track on a foreign show slips the mislabel check.
    from .langs import normalize_lang

    norm = [normalize_lang(l) or "und" for l in audio_langs]
    if not norm:
        # Empty audio_langs list = probe ran but found nothing → undetected,
        # which IS a bazarr-blind candidate (Bazarr also has nothing to go on).
        return True
    # Mislabeled signature: every detected track is English OR und.
    non_und = [l for l in norm if l not in ("", "und")]
    if not non_und:
        # All und → undetected, treat as candidate.
        return True
    return all(l == "en" for l in non_und)  # norm is ISO-639-1


def _is_en_sidecar_for(srt_path: str, file_stem: str, suffixes: tuple[str, ...] = (".srt",)) -> bool:
    """True if `srt_path` looks like an English sidecar for the video whose
    stem (filename minus extension) is `file_stem`. Tolerates Plex-style
    naming (<stem>.en.srt, <stem>.eng.srt) plus engine-suffix variants
    (<stem>.en.alass.srt, etc) since subsyncarr produces multiples.

    [#594] `suffixes` exists so the same token rule decides English-ness for
    image pairs (`.idx`) too. One rule, one place: subgen parses the language
    from the FILENAME, so subarr must agree with it or they disagree about
    whether a gap is fillable.
    """
    name = srt_path.rsplit("/", 1)[-1]
    low = name.lower()
    ext = next((sfx for sfx in suffixes if low.endswith(sfx)), None)
    if ext is None:
        return False
    base = name[: -len(ext)]
    if not base.startswith(file_stem):
        return False
    tail = base[len(file_stem) :]
    if not tail.startswith("."):
        return False
    parts = [p for p in tail.split(".") if p]
    # Any token equal to en/eng marks it English.
    return any(p.lower() in ("en", "eng") for p in parts)


def _is_plain_sidecar_for(srt_path: str, file_stem: str) -> bool:
    """True if `srt_path` is a plain `<stem>.srt` sidecar (no language token)
    for the video whose stem is `file_stem`."""
    if not file_stem:
        return False
    name = srt_path.rsplit("/", 1)[-1]
    low = name.lower()
    if not low.endswith(".srt"):
        return False
    return name[: -len(".srt")] == file_stem


def _bazarr_vouches_plain_srt(
    record: Any, plain_names: list[str], folder_name: str, sizes: dict[str, int]
) -> tuple[bool, dict | None]:
    """#684: True when a Bazarr movie record vouches for one of the plain .srt files."""
    if not isinstance(record, dict):
        return False, None
    subtitles = record.get("subtitles")
    if not isinstance(subtitles, list):
        return False, None
    names = set(plain_names)
    matched: list[tuple[dict, str]] = []
    for entry in subtitles:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path or not folder_name:
            continue
        segments = [s for s in path.replace("\\", "/").split("/") if s]
        if len(segments) < 2:
            continue
        name = segments[-1]
        if name not in names or segments[-2] != folder_name:
            continue
        matched.append((entry, name))
    missing = record.get("missing_subtitles")
    missing_ok = isinstance(missing, list) and not any(
        isinstance(e, dict) and isinstance(e.get("code2"), str) and e["code2"].strip().lower() == "en"
        for e in missing
    )
    if missing_ok:
        for entry, name in matched:
            code2 = entry.get("code2")
            if not (isinstance(code2, str) and code2.lower().strip() == "en"):
                continue
            forced = entry.get("forced")
            if not (forced is False or forced is None or forced == "False" or forced == "false"):
                continue
            file_size = entry.get("file_size")
            if type(file_size) is not int or name not in sizes or sizes[name] != file_size:
                continue
            return True, None
    for entry, _name in matched:
        code2 = entry.get("code2")
        if not isinstance(code2, str):
            continue
        value = code2.strip().lower()
        if value not in ("", "en"):
            label = entry.get("name")
            return False, {
                "code2": value,
                "name": label if isinstance(label, str) and label else value,
            }
    return False, None
