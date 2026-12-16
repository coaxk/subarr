"""Path translation between the GUI's canonical form and the filesystem.

Four representations exist (see docs/design-notes.md). The GUI holds the canonical
form — relative-to-media-root, forward-slash, no leading slash — and converts at
boundaries.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from .config import settings
from .libraries import Library

if TYPE_CHECKING:
    from .subgen_workers import Worker

log = logging.getLogger(__name__)


# Video containers subarr probes and sends to subgen. The one list for the whole
# app (#560): every entry must also be in subgen's VIDEO_EXTENSIONS, or subarr
# would schedule files subgen refuses. `.wmv`, `.mpg` and `.mpeg` were missing
# until 2.7.11, so those files sat in Coverage's Analyzing bucket forever.
VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".m4v", ".mov", ".webm", ".ts",
    ".wmv", ".asf", ".mpg", ".mpeg", ".m2ts", ".flv", ".f4v", ".ogv", ".3gp", ".divx",
}  # fmt: skip

# Disc-image / archive containers we can't per-episode probe or transcribe.
# A multi-episode .iso resolves (via Sonarr's episodeFile) to ONE disc path
# for every episode it contains — ffprobe can't yield per-episode audio and
# subgen can't transcribe it per-episode, so such rows can never become real
# gaps. They're disqualified from coverage ("unsupported") rather than left
# stuck in "Analyzing" forever (#96/#62).
UNSUPPORTED_EXTS = {".iso", ".img", ".nrg", ".mdf", ".bin"}


class PathOutsideRootError(ValueError):
    """The requested path escapes media_root via .. or symlinks."""


class WorkerNotMountedError(PathOutsideRootError):
    """The worker has no mount path for the canonical's library (#674)."""


def _split_canonical(canonical: str) -> tuple[str, str]:
    """Split a canonical into (slug, relative). A leading '@<slug>/' head
    yields that slug; otherwise slug is '' (the default library 0). The
    relative part is stripped of surrounding slashes.

    '@disk2/Movies/x' -> ('disk2', 'Movies/x')
    'TV/Show'         -> ('', 'TV/Show')
    '@disk2'          -> ('disk2', '')
    """
    s = (canonical or "").strip()
    if s.startswith("@"):
        head, _, rest = s[1:].partition("/")
        return head, rest.strip("/")
    return "", s.strip("/")


def relative_part(canonical: str) -> str:
    """The canonical's path inside its library, without the '@<slug>/' head."""
    return _split_canonical(canonical)[1]


def prune_scope(canonical: str) -> tuple[str, str]:
    """The (library, top folder) scope of a canonical path.

    '@anime/Movies/A/a.mkv' -> ('anime', 'Movies'); 'TV/Show/e.mkv' ->
    ('', 'TV'); '@x/a.mkv' -> ('x', '').
    """
    slug, rel = _split_canonical(canonical)
    parts = rel.split("/") if rel else []
    return slug, parts[0] if len(parts) >= 2 else ""


def _library_by_slug(slug: str) -> Library:
    """Resolve a library by slug. Unknown slug is a path-resolution error."""
    for lib in settings.libraries:
        if lib.slug == slug:
            return lib
    raise PathOutsideRootError(f"unknown library @{slug}")


def library_for_canonical(canonical: str) -> Library:
    """Public, fail-soft resolver: a canonical's '@<slug>/' head -> its Library.
    Unknown/empty slug returns library 0 (the default) rather than raising —
    callers (clients_for, #161) must degrade to instance 0, never crash a row.
    """
    slug, _rel = _split_canonical(canonical)
    try:
        return _library_by_slug(slug)
    except PathOutsideRootError:
        return _library_by_slug("")


def library_label(canonical: str) -> dict[str, str]:
    """#378: the provenance label {slug, name} for a row's library, resolved from
    its canonical path. Fail-soft to library 0 (library_for_canonical never
    raises). A default-library row gets slug "" — the UI renders no chip for it,
    so single-library installs stay visually identical. Shared by the coverage
    rows and the Queue/Review/Aftercare/Activity surfaces."""
    lib = library_for_canonical(canonical or "")
    return {"slug": lib.slug, "name": lib.name}


def canonical_to_fs(canonical: str) -> Path:
    """Resolve a canonical to an absolute filesystem path under its library's
    root, guarding against traversal. A leading '@<slug>/' selects the
    library; no head means library 0 (media_root). Empty relative part means
    the library root itself."""
    slug, rel_str = _split_canonical(canonical)
    rel = PurePosixPath(rel_str)
    if any(part == ".." for part in rel.parts):
        raise PathOutsideRootError(canonical)
    lib = _library_by_slug(slug)
    root = lib.fs_root.resolve()
    target = (root / Path(*rel.parts)).resolve()
    try:
        target.relative_to(root)
    except ValueError as e:
        raise PathOutsideRootError(canonical) from e
    return target


# #483: roots already reported as ambiguous, so a hot path does not log on
# every call. Process-local and best-effort; the point is that the operator
# sees it once, not that the count is exact.
_warned_ambiguous_roots: set[str] = set()


def _warn_ambiguous_root(root: Path, a: Library, b: Library) -> None:
    """Surface two libraries sharing a filesystem root.

    The tie-break below is a reasonable guess, not a truth: from the path
    alone these libraries are indistinguishable. build_libraries rejects a
    duplicate arr_prefix for exactly this reason, but cannot reject a
    duplicate fs_root, because invalid library config is handled fail-soft
    by falling back to the single default library, which would silently
    delete the user's second library instead of fixing it.
    """
    key = str(root)
    if key in _warned_ambiguous_roots:
        return
    _warned_ambiguous_roots.add(key)
    log.warning(
        "libraries %r and %r share fs_root %s; a path under it cannot be "
        "attributed from the filesystem alone. Preferring the configured "
        "library over the default. Give them distinct roots to remove the "
        "ambiguity.",
        a.slug or "(default)",
        b.slug or "(default)",
        key,
    )


def fs_to_canonical(p: Path) -> str:
    """Inverse of canonical_to_fs: find the owning library (longest-matching
    fs_root) and emit its canonical, prefixing '@<slug>/' for non-default
    libraries. Raises PathOutsideRootError (a ValueError subclass, preserving
    the previous raise-type contract) if p is under no library root."""
    rp = p.resolve()
    best: tuple[Path, PurePosixPath, Library] | None = None
    for lib in settings.libraries:
        root = lib.fs_root.resolve()
        try:
            rel = PurePosixPath(rp.relative_to(root).as_posix())
        except ValueError:
            continue
        if best is None:
            best = (root, rel, lib)
            continue
        best_root, _best_rel, best_lib = best
        depth, best_depth = len(root.parts), len(best_root.parts)
        if depth > best_depth:
            best = (root, rel, lib)
        elif depth == best_depth:
            # #483: an EQUAL-length match is genuinely ambiguous. This used to
            # be decided by list order, and library 0 is always first, so two
            # libraries sharing an fs_root handed every path to the default and
            # silently dropped the '@<slug>/' head. That head selects the
            # library, hence the subgen_prefix, so losing it produced a
            # wrong-but-plausible subgen path, a 404, and subarr reporting
            # "file removed" for a file that was sitting right there.
            #
            # Prefer the EXPLICITLY configured library over the catch-all
            # default: a user who created a second library rooted at the same
            # place clearly meant files there to belong to it. Between two
            # slugged libraries it stays list-ordered, which is arbitrary but
            # deterministic; nothing in the path can distinguish them.
            _warn_ambiguous_root(root, best_lib, lib)
            if lib.slug and not best_lib.slug:
                best = (root, rel, lib)
    if best is None:
        raise PathOutsideRootError(str(p))
    _, rel, lib = best
    rel_posix = rel.as_posix()
    if lib.slug:
        return f"@{lib.slug}/{rel_posix}" if rel_posix != "." else f"@{lib.slug}/"
    # Fix B (#285): when the path IS the default library root, rel_posix is "."
    # which is not a valid canonical. Return "" (empty = library root).
    return "" if rel_posix == "." else rel_posix


def worker_prefix(worker: Worker | None, lib: Library) -> str | None:
    """The subgen-space prefix this worker sees `lib` under (#674).

    An explicit path override (including NOT_MOUNTED -> None) wins; otherwise
    the library's own subgen_prefix is inherited. No worker means no overrides.
    """
    if worker is None:
        return lib.subgen_prefix
    if lib.slug in worker.path_overrides:
        return worker.path_overrides[lib.slug]
    return lib.subgen_prefix


def worker_mounts(worker: Worker | None, canonical: str) -> bool:
    """Whether `worker` mounts the library that `canonical` belongs to (#674)."""
    lib = library_for_canonical(canonical)
    return worker_prefix(worker, lib) is not None


def canonical_to_subgen_batch(canonical: str, worker: Worker | None = None) -> str:
    """Form the `directory` query value subgen's /batch expects.

    Subgen's compose mounts `/mnt/nas/Media:/media`, so files are at
    `/media/TV/...`, `/media/Movies/...`, etc. NOT `/media/library/...`
    (that's subarr's own mount). The prefix is configurable via
    SUBGEN_MEDIA_PREFIX in case a future deployment differs.

    Verified against Subgenscan.ps1 V69 line 353 (the canonical PS driver):
    `$encodedPath = "/media/$encodedFolder"` — same prefix.

    Note: the original `/media/library/` prefix was wrong since Phase 1 but
    never surfaced because every scan test mocked subgen with a transport
    that ignored the directory= value. First live end-to-end scan caught it.
    """
    slug, rel = _split_canonical(canonical)
    lib = _library_by_slug(slug)
    raw_prefix = worker_prefix(worker, lib)
    if raw_prefix is None:
        raise WorkerNotMountedError(f"worker does not mount library {lib.slug!r}")
    prefix = raw_prefix.rstrip("/")
    if rel:
        return f"{prefix}/{rel}"
    return prefix + "/"


def match_subgen_path(subgen_path: str, worker: Worker | None = None) -> tuple[Library, str] | None:
    """Longest-prefix match of a subgen-space path over the libraries `worker`
    mounts (#674). Returns (library, relative) or None; logs nothing."""
    p = (subgen_path or "").strip()
    best: Library | None = None
    best_len = -1
    best_prefix = ""
    for lib in settings.libraries:
        raw_prefix = worker_prefix(worker, lib)
        if raw_prefix is None:
            continue
        prefix = raw_prefix.rstrip("/")
        if prefix and (p == prefix or p.startswith(prefix + "/")) and len(prefix) > best_len:
            best, best_len, best_prefix = lib, len(prefix), prefix
    if best is None:
        return None
    rel = "" if p == best_prefix else p[len(best_prefix) + 1 :].strip("/")
    return best, rel


def subgen_to_canonical(subgen_path: str, worker: Worker | None = None) -> str:
    """Inverse of canonical_to_subgen_batch: map a subgen-space absolute
    path (e.g. `/media/TV/Show/file.mkv`) back to subarr's canonical form
    (`TV/Show/file.mkv`).

    Used by the WEBHOOK_URL_COMPLETED receiver (#87): subgen's completion
    webhook reports the source file at its OWN mount path, which is the
    `subgen_media_prefix` prefix. We strip that prefix to get the canonical
    key the provenance ledger is indexed by.

    If the path doesn't start with any configured prefix, it's returned
    stripped of leading slashes as a best-effort canonical — the caller
    will simply find no matching ledger entry, which is benign.

    #134 Phase 1: picks the library whose subgen_prefix is the longest match
    and prefixes '@<slug>/' for non-default libraries. Library 0 output is
    byte-identical to the previous single-prefix behavior.
    """
    p = (subgen_path or "").strip()
    matched = match_subgen_path(subgen_path, worker)
    if matched is None:
        if p:
            # #285 NIT: nothing matched a configured subgen_prefix. We still
            # return a best-effort canonical, but a completion webhook landing
            # here silently misses its provenance-ledger entry — surface it so a
            # misconfigured subgen_media_prefix (esp. multi-library #161) is
            # diagnosable rather than a silent no-op.
            log.warning(
                "subgen_to_canonical: %r matched no configured subgen_prefix; "
                "completion ledger lookup will miss",
                subgen_path,
            )
        return p.strip("/")
    best, rel = matched
    if best.slug:
        return f"@{best.slug}/{rel}" if rel else f"@{best.slug}/"
    return rel


def strip_arr_prefix(arr_path: str | None, prefix: str | None = None) -> str | None:
    """Strip an *arr's container-view path prefix to canonical form.

    Sonarr/Radarr report paths in THEIR container's mount namespace (e.g.
    'path': '/data/Media/TV/Foo'); stripping the configured prefix yields
    subarr's canonical 'TV/Foo'. Falsy input passes through unchanged
    (None → None, '' → '').

    Two modes:
    - Explicit ``prefix=`` (Phase 0 seam): strip exactly that prefix, emit a
      library-0-namespace canonical (no '@head'). Back-compat / tests.
    - Library-aware (``prefix is None``): pick the library whose ``arr_prefix``
      is the LONGEST match for ``arr_path``, strip it, and prefix '@<slug>/'
      for non-default libraries. With a single library this is byte-identical
      to the old single-prefix strip. A path matching no library passes
      through slash-stripped (unchanged from before).
    """
    if not arr_path:
        return arr_path

    if prefix is not None:
        # Fix A (#285): normalize backslashes so Windows arr paths match
        # forward-slash prefixes.
        s = arr_path.replace("\\", "/")
        p = (prefix or "").replace("\\", "/")
        if p:
            # Trailing-slash-aware: only match at a slash boundary so
            # /data/Media does not mis-strip /data/MediaExtra/...
            p_norm = p.rstrip("/")
            if s == p_norm or s.startswith(p_norm + "/"):
                s = s[len(p_norm) :]
        return s.strip("/")

    # Fix A (#285): normalize backslashes once, then compare against
    # forward-slash arr_prefix values.
    arr_path_norm = arr_path.replace("\\", "/")
    best: Library | None = None
    best_len = -1
    for lib in settings.libraries:
        ap = lib.arr_prefix.replace("\\", "/") if lib.arr_prefix else ""
        ap_norm = ap.rstrip("/")
        if (
            ap_norm
            and (arr_path_norm == ap_norm or arr_path_norm.startswith(ap_norm + "/"))
            and len(ap_norm) > best_len
        ):
            best, best_len = lib, len(ap_norm)
    if best is None:
        return arr_path_norm.strip("/")
    rel = arr_path_norm[best_len:].strip("/")
    if best.slug:
        return f"@{best.slug}/{rel}" if rel else f"@{best.slug}/"
    return rel


def image_sidecar_names(parent: Path, stem: str) -> list[str]:
    """#594: names of COMPLETE external image-subtitle pairs for `<stem>`.

    A VobSub sidecar is two files: a `.idx` index and the `.sub` bitmap blob it
    indexes into. Only the `.idx` name is returned, and only when its `.sub`
    partner is present — a lone `.idx` indexes nothing, and a lone `.sub` is
    not evidence of VobSub at all, because `.sub` is also MicroDVD's TEXT
    extension. Requiring the pair is what keeps a half-copied rip from
    suppressing a real subtitle gap.

    Extensions are matched case-insensitively: DVD rippers emit `.IDX`/`.SUB`,
    and a case-sensitive check would lose whole libraries.

    Compared LITERALLY, never as a glob, for the reason in `srt_sidecar_names`:
    `[...]` is a character class in a glob and release names are full of
    brackets. Sorted, so the caller never depends on directory order.
    """
    try:
        with os.scandir(parent) as entries:
            names = [e.name for e in entries if e.name.startswith(stem) and e.is_file()]
    except OSError:
        return []
    have = {n.lower() for n in names}
    return sorted(n for n in names if n.lower().endswith(".idx") and (n[:-4] + ".sub").lower() in have)


def srt_sidecar_names(parent: Path, stem: str) -> list[str]:
    """#558: names of the `<stem>*.srt` files in `parent`, compared LITERALLY.

    Never a glob. In a glob, `[...]` is a character class, and release names are
    full of brackets (`Show - S01E01 [HEVC+x265 Priority].mkv`), so
    `parent.glob(f"{stem}*.srt")` could not match the video's own subtitle and
    could match another video's (`Show [a]*.srt` matches `Show a.en.srt`).
    Sorted, so the caller's choice never depends on directory order.
    """
    try:
        with os.scandir(parent) as entries:
            return sorted(
                e.name for e in entries if e.name.startswith(stem) and e.name.endswith(".srt") and e.is_file()
            )
    except OSError:
        return []
