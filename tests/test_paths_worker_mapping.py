"""Per-worker subgen path mapping (#674, #679)."""

from __future__ import annotations

import logging

import pytest

from subarr.subgen_workers import Worker


def _worker(path_overrides=None, worker_id="w2"):
    return Worker(worker_id, worker_id, "http://x", path_overrides=path_overrides or {})


def test_none_and_plain_primary_are_byte_identical(two_libraries):
    from subarr import paths

    primary = Worker("primary", "s", "http://x")
    for canonical, expected in [
        ("TV/a.mkv", "/media/TV/a.mkv"),
        ("@disk2/M/b.mkv", "/media2/M/b.mkv"),
        ("@disk2/", "/media2/"),
        ("", "/media/"),
    ]:
        assert paths.canonical_to_subgen_batch(canonical) == expected
        assert paths.canonical_to_subgen_batch(canonical, primary) == expected
    for subgen_path, expected in [
        ("/media/TV/a.mkv", "TV/a.mkv"),
        ("/media2/M/b.mkv", "@disk2/M/b.mkv"),
        ("/nope/x", "nope/x"),
    ]:
        assert paths.subgen_to_canonical(subgen_path) == expected
        assert paths.subgen_to_canonical(subgen_path, primary) == expected


def test_inherit_uses_library_prefix(two_libraries):
    from subarr import paths

    assert paths.canonical_to_subgen_batch("TV/a.mkv", _worker({})) == "/media/TV/a.mkv"


def test_override_replaces_prefix_and_strips_trailing_slash(two_libraries):
    from subarr import paths

    w = _worker({"": "/data/m/"})
    assert paths.canonical_to_subgen_batch("TV/a.mkv", w) == "/data/m/TV/a.mkv"
    assert paths.canonical_to_subgen_batch("", w) == "/data/m/"


def test_not_mounted_raises(two_libraries):
    from subarr import paths

    w = _worker({"disk2": None})
    with pytest.raises(paths.WorkerNotMountedError) as exc:
        paths.canonical_to_subgen_batch("@disk2/x.mkv", w)
    assert isinstance(exc.value, paths.PathOutsideRootError)
    assert paths.canonical_to_subgen_batch("TV/a.mkv", w) == "/media/TV/a.mkv"


def test_worker_mounts_booleans(two_libraries):
    from subarr import paths

    unmounted = _worker({"disk2": None})
    assert paths.worker_mounts(unmounted, "@disk2/x") is False
    assert paths.worker_mounts(unmounted, "TV/a") is True
    assert paths.worker_mounts(None, "@disk2/x") is True
    assert paths.worker_mounts(_worker({"": None}), "@unknownslug/x") is False


def test_override_for_deleted_library_ignored(two_libraries):
    from subarr import paths

    w = _worker({"gone": "/x"})
    assert paths.canonical_to_subgen_batch("TV/a.mkv", w) == "/media/TV/a.mkv"
    assert paths.canonical_to_subgen_batch("@disk2/M/b.mkv", w) == "/media2/M/b.mkv"


def test_new_library_without_override_inherits(two_libraries):
    from subarr import paths

    w = _worker({"": "/d"})
    assert paths.canonical_to_subgen_batch("@disk2/x", w) == "/media2/x"


def test_reverse_uses_worker_prefixes(two_libraries, caplog):
    from subarr import paths

    w = _worker({"": "/d"})
    assert paths.subgen_to_canonical("/d/TV/a.mkv", w) == "TV/a.mkv"
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert paths.subgen_to_canonical("/d/TV/a.mkv") == "d/TV/a.mkv"
    assert any("matched no configured subgen_prefix" in r.getMessage() for r in caplog.records)


def test_reverse_skips_unmounted_library(two_libraries):
    from subarr import paths

    w = _worker({"disk2": None})
    assert paths.subgen_to_canonical("/media2/M/b.mkv", w) == "media2/M/b.mkv"


def test_reverse_unmounted_first_library_still_matches_later_ones(two_libraries):
    # Library 0 comes first in settings.libraries: skipping it must not end the scan.
    from subarr import paths

    w = _worker({"": None})
    assert paths.subgen_to_canonical("/media2/M/b.mkv", w) == "@disk2/M/b.mkv"
    lib, rel = paths.match_subgen_path("/media2/M/b.mkv", w)
    assert (lib.slug, rel) == ("disk2", "M/b.mkv")
    assert paths.match_subgen_path("/media/TV/a.mkv", w) is None


def test_reverse_longest_prefix_wins_per_worker(two_libraries):
    from subarr import paths

    w = _worker({"": "/m", "disk2": "/m/d2"})
    assert paths.subgen_to_canonical("/m/d2/x", w) == "@disk2/x"
    assert paths.subgen_to_canonical("/m/x", w) == "x"


def test_match_subgen_path_none_when_unmatched_and_no_warning(two_libraries, caplog):
    from subarr import paths
    from subarr.config import settings

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert paths.match_subgen_path("/nope/x") is None
    assert caplog.records == []
    disk2 = next(lib for lib in settings.libraries if lib.slug == "disk2")
    assert paths.match_subgen_path("/media2/M/b.mkv") == (disk2, "M/b.mkv")


def test_unknown_slug_with_worker_raises_like_without(two_libraries):
    from subarr import paths

    w = _worker({"": "/d"})
    with pytest.raises(paths.PathOutsideRootError) as with_worker:
        paths.canonical_to_subgen_batch("@zzz/x", w)
    with pytest.raises(paths.PathOutsideRootError) as without_worker:
        paths.canonical_to_subgen_batch("@zzz/x")
    assert type(with_worker.value) is paths.PathOutsideRootError
    assert str(with_worker.value) == str(without_worker.value)
