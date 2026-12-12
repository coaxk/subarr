"""#684: a plain <stem>.srt that Bazarr records as English is marked via Bazarr.

Rows are built the way tests/test_radarr_plain_sidecar_671.py builds them: a
real plain .srt on disk, so the size check runs for real, and a verified movie
row from the probe index. The Bazarr lookup is a fake async function.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

_SRT_TEXT = "1\n00:00:01,000 --> 00:00:02,000\nhi\n"
_SRT_SIZE = len(_SRT_TEXT.encode("utf-8"))
_DEFAULT = object()


def _movie(rid, title):
    return {
        "id": rid,
        "title": title,
        "hasFile": True,
        "monitored": True,
        "path": f"/data/Media/Movies/{title}",
        "movieFile": {"path": f"/data/Media/Movies/{title}/{title}.mkv"},
        "originalLanguage": {"name": "English"},
        "tags": [],
    }


def _probe(canonical, *, embedded_en: bool):
    from subarr.media_probe import AudioStream, ProbeResult, SubtitleStream

    subs = []
    if embedded_en:
        subs = [
            SubtitleStream(
                index=0,
                language="eng",
                codec="subrip",
                title=None,
                default=False,
                forced=False,
                sdh=False,
                commentary=False,
            )
        ]
    return ProbeResult(
        canonical_path=canonical,
        audio=[AudioStream(index=0, language="eng", codec="aac", title=None, default=True)],
        subtitles=subs,
    )


def _seed(media_root, title, *names):
    d = media_root / "Movies" / title
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{title}.mkv").write_bytes(b"")
    for name in names:
        (d / name).write_bytes(_SRT_TEXT.encode("utf-8"))


def _verified_idx(title, *, embedded_en=False):
    return {
        f"Movies/{title}": [
            (f"Movies/{title}/{title}.mkv", _probe(f"Movies/{title}/{title}.mkv", embedded_en=embedded_en))
        ]
    }


class _Lookup:
    def __init__(self, records=None, exc=None, on_call=None):
        self.records = [] if records is None else records
        self.exc = exc
        self.on_call = on_call
        self.calls = []

    async def __call__(self, ids):
        self.calls.append(list(ids))
        if self.on_call is not None:
            self.on_call(ids)
        if self.exc is not None:
            raise self.exc
        return self.records


def _run(movies, items, idx, *, bazarr_movies=None):
    from subarr.coverage_engine import _add_radarr_blind_movie_rows

    activity = {"now_playing_titles": set(), "transcoding_titles": set(), "audio_lang_hints": {}}
    sources: dict = {}
    rows = asyncio.run(
        _add_radarr_blind_movie_rows(
            movies,
            items,
            radarr_tags={},
            radarr_missing_ids=set(),
            radarr_recent_ids={},
            activity=activity,
            tt_signals={},
            probe_by_series_prefix=idx,
            failed_idx={},
            user_verifications={},
            whisper_verifications={},
            plex_hints={},
            sources=sources,
            ignore_forced_subtitles=False,
            ignore_image_subtitles=False,
            bazarr_movies=bazarr_movies,
        )
    )
    return rows, sources


def _row(rows, title):
    return {it.title: it for it in rows}[title]


def _entry(
    title,
    *,
    path=_DEFAULT,
    code2="en",
    name="English",
    forced=False,
    hi=False,
    file_size=_SRT_SIZE,
    **extra,
):
    entry = {
        "code2": code2,
        "code3": "eng",
        "name": name,
        "forced": forced,
        "hi": hi,
        "path": f"/data/Media/Movies/{title}/{title}.srt" if path is _DEFAULT else path,
        "file_size": file_size,
        "embedded_track_id": None,
        "id": 1,
    }
    entry.update(extra)
    return entry


def _record(rid, subtitles, missing=_DEFAULT):
    return {
        "radarrId": rid,
        "subtitles": subtitles,
        "missing_subtitles": [] if missing is _DEFAULT else missing,
    }


# ── 5.2 table ────────────────────────────────────────────────────────


def test_e1_verified_plain_srt_recorded_as_en_is_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title)])])
    rows, sources = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True
    assert row.sidecar_bazarr_lang is None
    assert sources["radarr_movie_coverage"]["via_bazarr"] == 1


def test_e2_hebrew_entry_records_language(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, code2="he", name="Hebrew")])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang == {"code2": "he", "name": "Hebrew"}


@pytest.mark.parametrize("code2", ["EN", " en "])
def test_e3_upper_case_and_padded_en_are_marked(subarr_env, media_root, code2):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, code2=code2)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("forced", [True, "True", 1, "yes"])
def test_e4_forced_entries_are_not_marked(subarr_env, media_root, forced):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, forced=forced)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("forced", [False, None, "False", "false", "__absent__"])
def test_e4b_non_forced_entries_are_marked(subarr_env, media_root, forced):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    entry = _entry(title)
    if forced == "__absent__":
        del entry["forced"]
    else:
        entry["forced"] = forced
    lookup = _Lookup([_record(7, [entry])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True


def test_e5_hi_does_not_matter(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, hi=True)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert _row(rows, title).via_bazarr is True


def test_e6_missing_en_blocks_the_mark(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    missing = [{"name": "English", "code2": "en", "code3": "eng", "forced": False, "hi": False}]
    lookup = _Lookup([_record(7, [_entry(title)], missing=missing)])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e7_missing_only_fr_is_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    missing = [{"name": "French", "code2": "fr", "code3": "fra", "forced": False, "hi": False}]
    lookup = _Lookup([_record(7, [_entry(title)], missing=missing)])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True


@pytest.mark.parametrize("missing", [None, "en"])
def test_e7b_missing_subtitles_not_a_list_blocks_the_mark(subarr_env, media_root, missing):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title)], missing=missing)])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e8_movie_unknown_to_bazarr_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(99, [_entry(title)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e9_tokenised_en_srt_does_not_vouch_for_plain_srt(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, path=f"/data/Media/Movies/{title}/{title}.en.srt")])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize(
    ("disk_name", "bazarr_name"),
    [
        ("Movie A (2001).srt", "MOVIE A (2001).srt"),
        ("Movie A (2001).SRT", "Movie A (2001).srt"),
    ],
)
def test_e10_name_matching_is_exact_and_case_sensitive(subarr_env, media_root, disk_name, bazarr_name):
    title = "Movie A (2001)"
    _seed(media_root, title, disk_name)
    lookup = _Lookup([_record(7, [_entry(title, path=f"/data/Media/Movies/{title}/{bazarr_name}")])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False


def test_e11_windows_style_path_is_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    path = f"D:\\Movies\\{title}\\{title}.srt"
    lookup = _Lookup([_record(7, [_entry(title, path=path)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert _row(rows, title).via_bazarr is True


@pytest.mark.parametrize(
    "path",
    [
        r"D:\Movies\Movie A (2001)\Subs\Movie A (2001).srt",
        r"D:\Movies\Other\Movie A (2001).srt",
    ],
)
def test_e11b_same_name_under_another_folder_is_not_marked(subarr_env, media_root, path):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, path=path)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False


def test_e11c_one_segment_path_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, path=f"{title}.srt")])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert _row(rows, title).via_bazarr is False


def test_e12_embedded_en_entry_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    entry = _entry(title, path=None, embedded_track_id=0)
    lookup = _Lookup([_record(7, [entry])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("code2", ["__absent__", None, 7, ""])
def test_e13_non_en_code2_values_are_not_marked(subarr_env, media_root, code2):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    entry = _entry(title)
    if code2 == "__absent__":
        del entry["code2"]
    else:
        entry["code2"] = code2
    lookup = _Lookup([_record(7, [entry])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("mode", ["subtitles_not_list", "record_not_dict", "entry_not_dict", "path_number"])
def test_e14_malformed_shapes_do_not_raise_or_mark(subarr_env, media_root, mode):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    if mode == "subtitles_not_list":
        lookup = _Lookup([{"radarrId": 7, "subtitles": {}, "missing_subtitles": []}])
    elif mode == "record_not_dict":
        lookup = _Lookup(["not a dict"])
    elif mode == "entry_not_dict":
        lookup = _Lookup([_record(7, ["not a dict"])])
    else:
        lookup = _Lookup([_record(7, [_entry(title, path=123)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e15_he_then_en_marks_with_no_language(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(
        [
            _record(
                7,
                [
                    _entry(title, code2="he", name="Hebrew"),
                    _entry(title, code2="en", name="English"),
                ],
            )
        ]
    )
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True
    assert row.sidecar_bazarr_lang is None


def test_e15b_he_then_fr_records_the_first_language(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(
        [
            _record(
                7,
                [
                    _entry(title, code2="he", name="Hebrew"),
                    _entry(title, code2="fr", name="French"),
                ],
            )
        ]
    )
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang == {"code2": "he", "name": "Hebrew"}


def test_e16_file_size_off_by_one_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, file_size=_SRT_SIZE + 1)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("file_size", [None, "5", True])
def test_e16b_non_int_file_size_is_not_marked(subarr_env, media_root, file_size):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, file_size=file_size)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False


def test_e16c_unstattable_file_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    target = media_root / "Movies" / title / f"{title}.srt"
    lookup = _Lookup([_record(7, [_entry(title)])], on_call=lambda ids: target.unlink())
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e16d_forced_and_hi_together_is_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title, forced=True, hi=True)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert _row(rows, title).via_bazarr is False


@pytest.mark.parametrize("canonical", ["Movies/Movie A (2001)/", "@disk2/Movies/Movie A (2001)"])
def test_e16e_folder_name_is_the_last_segment(subarr_env, canonical):
    from subarr.coverage_engine import _bazarr_vouches_plain_srt

    folder = canonical.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    record = _record(7, [_entry("Movie A (2001)")])
    marked, lang = _bazarr_vouches_plain_srt(
        record, ["Movie A (2001).srt"], folder, {"Movie A (2001).srt": _SRT_SIZE}
    )

    assert marked is True
    assert lang is None


def test_e17_integration_error_is_logged_once_and_not_marked(subarr_env, media_root, caplog):
    from subarr.integrations import IntegrationError

    caplog.set_level(logging.WARNING, logger="subarr.coverage_engine")
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(exc=IntegrationError("bazarr /api/movies: HTTP 500: boom"))
    rows, sources = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert sources["radarr_movie_coverage"]["via_bazarr"] == 0
    assert sources["radarr_movie_coverage"]["via_bazarr_error"] == ("bazarr /api/movies: HTTP 500: boom")
    warnings = [
        r for r in caplog.records if r.name == "subarr.coverage_engine" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1


@pytest.mark.parametrize("records", [{"data": []}, ["nope", 7]])
def test_e17b_non_list_and_non_dict_records_are_ignored(subarr_env, media_root, records):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(records)
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e18_no_lookup_leaves_rows_unmarked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    rows, sources = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=None)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None
    assert sources["radarr_movie_coverage"]["via_bazarr"] == 0
    assert "via_bazarr_error" not in sources["radarr_movie_coverage"]


def test_e19_no_plain_srt_does_not_call_bazarr(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title)
    lookup = _Lookup([])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert lookup.calls == []
    assert _row(rows, title).sidecar_no_lang == []


def test_e20_unprobed_row_is_not_sent_and_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title)])])
    rows, _ = _run([_movie(7, title)], [], {}, bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.verification_state == "unprobed"
    assert row.via_bazarr is False
    assert lookup.calls == []


def test_e21_row_without_radarr_id_is_not_sent_and_not_marked(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title)])])
    rows, _ = _run([_movie(None, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert lookup.calls == []


def test_e22_candidate_ids_are_sorted_distinct_and_counted(subarr_env, media_root):
    title_a = "Movie A (2001)"
    title_b = "Movie B (2001)"
    _seed(media_root, title_a, f"{title_a}.srt")
    _seed(media_root, title_b, f"{title_b}.srt")
    movies = [_movie(9, title_a), _movie(3, title_b)]
    idx = {**_verified_idx(title_a), **_verified_idx(title_b)}
    lookup = _Lookup([_record(9, [_entry(title_a)])])
    rows, sources = _run(movies, [], idx, bazarr_movies=lookup)

    assert lookup.calls == [[3, 9]]
    assert _row(rows, title_a).via_bazarr is True
    assert _row(rows, title_b).via_bazarr is False
    assert sources["radarr_movie_coverage"]["via_bazarr"] == 1
    assert sources["radarr_movie_coverage"]["movies_added"] == 2


def test_e23_first_duplicate_record_is_used(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(
        [
            _record(7, [_entry(title)]),
            _record(7, [_entry(title, code2="he", name="Hebrew")]),
        ]
    )
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is True
    assert row.sidecar_bazarr_lang is None


@pytest.mark.parametrize("radarr_id", ["7", True])
def test_e24_non_int_record_radarr_id_is_not_matched(subarr_env, media_root, radarr_id):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(radarr_id, [_entry(title)])])
    rows, _ = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)
    row = _row(rows, title)

    assert row.via_bazarr is False
    assert row.sidecar_bazarr_lang is None


def test_e25_150_candidates_make_one_lookup(subarr_env, media_root):
    movies = []
    idx = {}
    for i in range(1, 151):
        title = f"Movie {i} (2001)"
        _seed(media_root, title, f"{title}.srt")
        movies.append(_movie(i, title))
        idx.update(_verified_idx(title))
    lookup = _Lookup([])
    _run(movies, [], idx, bazarr_movies=lookup)

    assert len(lookup.calls) == 1
    assert lookup.calls[0] == list(range(1, 151))


def test_e26_to_dict_and_from_dict_round_trip_new_fields(subarr_env):
    from subarr.coverage_engine import CoverageItem

    item = CoverageItem(
        media_type="movie",
        title="Movie A (2001)",
        via_bazarr=True,
        sidecar_bazarr_lang={"code2": "he", "name": "Hebrew"},
    )
    d = item.to_dict()
    rebuilt = CoverageItem.from_dict(d)

    assert d["via_bazarr"] is True
    assert d["sidecar_bazarr_lang"] == {"code2": "he", "name": "Hebrew"}
    assert rebuilt.via_bazarr is True
    assert rebuilt.sidecar_bazarr_lang == {"code2": "he", "name": "Hebrew"}


def test_e27_from_dict_without_new_keys_uses_defaults(subarr_env):
    from subarr.coverage_engine import CoverageItem

    d = CoverageItem(media_type="movie", title="Movie A (2001)").to_dict()
    d.pop("via_bazarr", None)
    d.pop("sidecar_bazarr_lang", None)
    rebuilt = CoverageItem.from_dict(d)

    assert rebuilt.via_bazarr is False
    assert rebuilt.sidecar_bazarr_lang is None


def test_e28_marked_row_keeps_score_and_reasons(subarr_env, media_root):
    title_a = "Movie A (2001)"
    title_b = "Movie B (2001)"
    _seed(media_root, title_a, f"{title_a}.srt")
    _seed(media_root, title_b, f"{title_b}.srt")
    movies = [_movie(1, title_a), _movie(2, title_b)]
    idx = {**_verified_idx(title_a), **_verified_idx(title_b)}
    lookup = _Lookup([_record(1, [_entry(title_a)])])
    rows, _ = _run(movies, [], idx, bazarr_movies=lookup)
    marked = _row(rows, title_a)
    unmarked = _row(rows, title_b)

    assert marked.via_bazarr is True
    assert unmarked.via_bazarr is False
    assert marked.score == unmarked.score
    assert marked.score_reasons == unmarked.score_reasons


# ── Routing ──────────────────────────────────────────────────────────


class _StubClient:
    def __init__(self, configured=True):
        self._configured = configured

    def is_configured(self):
        return self._configured


def test_routing_bound_to_this_instance(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    client = _StubClient()
    got = _bazarr_client_for_radarr({"bz1": client}, {"bz1": "rad2"}, {"rad2"}, "rad2")
    assert got is client


def test_routing_bound_to_another_instance(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    client = _StubClient()
    got = _bazarr_client_for_radarr({"bz1": client}, {"bz1": "rad2"}, {"rad1", "rad2"}, "rad1")
    assert got is None


def test_routing_unbound_serves_instance_zero(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    client = _StubClient()
    got = _bazarr_client_for_radarr({"bz1": client}, {}, {""}, "")
    assert got is client


def test_routing_dangling_binding_serves_instance_zero(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    client = _StubClient()
    got = _bazarr_client_for_radarr({"bz1": client}, {"bz1": "gone"}, {""}, "")
    assert got is client
    assert _bazarr_client_for_radarr({"bz1": client}, {"bz1": "gone"}, {""}, "gone") is None


def test_routing_skips_unconfigured_and_uses_next_match(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    unconfigured = _StubClient(configured=False)
    configured = _StubClient()
    got = _bazarr_client_for_radarr(
        {"a": unconfigured, "b": configured}, {"a": "rad", "b": "rad"}, {"rad"}, "rad"
    )
    assert got is configured
    none = _bazarr_client_for_radarr({"a": unconfigured}, {"a": "rad"}, {"rad"}, "rad")
    assert none is None


def test_routing_two_matches_returns_first_in_dict_order(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    first = _StubClient()
    second = _StubClient()
    got = _bazarr_client_for_radarr(
        {"first": first, "second": second}, {"first": "rad", "second": "rad"}, {"rad"}, "rad"
    )
    assert got is first


def test_routing_empty_dict_returns_none(subarr_env):
    from subarr.coverage_engine import _bazarr_client_for_radarr

    assert _bazarr_client_for_radarr({}, {}, {""}, "") is None


def test_build_coverage_wires_the_lookup(subarr_env):
    import inspect

    from subarr import coverage_engine

    src = inspect.getsource(coverage_engine.build_coverage)
    assert "_bazarr_client_for_radarr(" in src
    assert "bazarr_movies=" in src


# ── Read-time filter ─────────────────────────────────────────────────


def _item_dict(*, via=False):
    return {
        "media_type": "movie",
        "verification_state": "verified",
        "via_bazarr": via,
        "embedded_en": None,
        "has_sub_on_disk": False,
        "pending_download": False,
        "wanted_langs": ["en"],
        "bazarr": {"missing_subtitles": ["en"]},
        "audio_langs": ["fr"],
        "original_language": "French",
    }


def _filter(body, **kw):
    from subarr.routers.coverage import _apply_filters_and_pack

    args = {
        "now": 0.0,
        "hide_embedded_en": True,
        "hide_stale_disk": True,
        "hide_english_audio": True,
        "hide_pending_download": True,
    }
    args.update(kw)
    return _apply_filters_and_pack(body, **args)


def test_filter_default_hides_marked_row_and_reports_totals(subarr_env):
    body = {"items": [_item_dict(via=True), _item_dict(via=False)], "totals": {"items": 2}}
    out = _filter(body)

    assert len(out["items"]) == 1
    assert out["items"][0]["via_bazarr"] is False
    assert out["totals"]["via_bazarr"] == 1
    assert out["totals"]["suppressed_by_via_bazarr"] == 1


def test_filter_false_returns_marked_row(subarr_env):
    body = {"items": [_item_dict(via=True), _item_dict(via=False)], "totals": {"items": 2}}
    out = _filter(body, hide_via_bazarr=False)

    assert len(out["items"]) == 2
    assert out["totals"]["via_bazarr"] == 1
    assert out["totals"]["suppressed_by_via_bazarr"] == 0


def test_filter_via_bazarr_total_is_zero_when_no_row_marked(subarr_env):
    body = {
        "items": [_item_dict(via=False)],
        "totals": {"items": 1},
    }
    out = _filter(
        body,
        hide_embedded_en=False,
        hide_stale_disk=False,
        hide_english_audio=False,
        hide_pending_download=False,
        hide_via_bazarr=False,
    )

    assert out["totals"]["via_bazarr"] == 0


@pytest.mark.parametrize("filters", [False, True])
def test_filter_leaves_caller_totals_dict_unchanged(subarr_env, filters):
    totals = {"items": 1}
    body = {"items": [_item_dict(via=filters)], "totals": totals}
    if filters:
        _filter(body)
    else:
        _filter(
            body,
            hide_embedded_en=False,
            hide_stale_disk=False,
            hide_english_audio=False,
            hide_pending_download=False,
            hide_via_bazarr=False,
        )

    assert totals == {"items": 1}
    assert body["totals"] is not totals


# ── Auto-queue ───────────────────────────────────────────────────────


def _auto_item(*, via_bazarr):
    from subarr.coverage_engine import CoverageItem

    return CoverageItem(
        media_type="movie",
        title="Movie A (2001)",
        canonical_path="Movies/Movie A (2001)",
        file_canonical_path="Movies/Movie A (2001)/Movie A (2001).mkv",
        bazarr_radarr_id=7,
        missing_subtitles=["en"],
        audio_langs=["fr"],
        original_language="French",
        monitored=True,
        verification_state="verified",
        score=500,
        via_bazarr=via_bazarr,
    )


def test_auto_queue_skips_marked_row_with_reason(subarr_env):
    from subarr.auto_queue import evaluate
    from subarr.schedule_store import MODE_AUTO_RULES, AutoQueueRules

    decisions = evaluate([_auto_item(via_bazarr=True)], AutoQueueRules(mode=MODE_AUTO_RULES))
    assert decisions[0].action == "skip"
    assert decisions[0].reason == "Bazarr records the plain .srt beside it as English"


def test_auto_queue_skips_marked_row_even_without_stale_disk_rule(subarr_env):
    from subarr.auto_queue import evaluate
    from subarr.schedule_store import MODE_AUTO_RULES, AutoQueueRules

    rules = AutoQueueRules(mode=MODE_AUTO_RULES, skip_stale_disk=False)
    decisions = evaluate([_auto_item(via_bazarr=True)], rules)
    assert decisions[0].action == "skip"
    assert decisions[0].reason == "Bazarr records the plain .srt beside it as English"


def test_auto_queue_queues_the_same_row_unmarked(subarr_env):
    from subarr.auto_queue import evaluate
    from subarr.schedule_store import MODE_AUTO_RULES, AutoQueueRules

    decisions = evaluate([_auto_item(via_bazarr=False)], AutoQueueRules(mode=MODE_AUTO_RULES))
    assert decisions[0].action == "queue"


def test_backfill_leaves_marked_row_out(subarr_env):
    from subarr.backfill import eligible_backfill_items
    from subarr.schedule_store import MODE_AUTO_RULES, AutoQueueRules

    out = eligible_backfill_items([_auto_item(via_bazarr=True)], AutoQueueRules(mode=MODE_AUTO_RULES))
    assert out == []


# ── review additions: guards that the table above could not make fail ──


def _vouch(entry, sizes, missing=None):
    from subarr.coverage_engine import _bazarr_vouches_plain_srt

    rec = {"radarrId": 1, "subtitles": [entry], "missing_subtitles": [] if missing is None else missing}
    return _bazarr_vouches_plain_srt(rec, ["F.srt"], "F", sizes)


def test_helper_marks_the_plain_baseline():
    entry = {"code2": "en", "forced": False, "path": "/m/F/F.srt", "file_size": 1}
    assert _vouch(entry, {"F.srt": 1}) == (True, None)


def test_helper_bool_file_size_never_equals_a_one_byte_file():
    entry = {"code2": "en", "forced": False, "path": "/m/F/F.srt", "file_size": True}
    assert _vouch(entry, {"F.srt": 1}) == (False, None)


@pytest.mark.parametrize("code2", ["EN", " en ", "En"])
def test_helper_missing_english_blocks_in_any_case_or_padding(code2):
    entry = {"code2": "en", "forced": False, "path": "/m/F/F.srt", "file_size": 1}
    assert _vouch(entry, {"F.srt": 1}, missing=[{"code2": code2}]) == (False, None)


def test_record_id_true_does_not_match_movie_id_one(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(True, [_entry(title)])])
    rows, _ = _run([_movie(1, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert lookup.calls == [[1]]
    assert _row(rows, title).via_bazarr is False


def test_row_with_a_non_int_radarr_id_is_not_sent(subarr_env, media_root):
    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup([_record(7, [_entry(title)])])
    rows, _ = _run([_movie("7", title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert lookup.calls == []
    assert _row(rows, title).via_bazarr is False


def test_lookup_error_text_is_cut_to_200_characters(subarr_env, media_root):
    from subarr.integrations import IntegrationError

    title = "Movie A (2001)"
    _seed(media_root, title, f"{title}.srt")
    lookup = _Lookup(exc=IntegrationError("x" * 500))
    _, sources = _run([_movie(7, title)], [], _verified_idx(title), bazarr_movies=lookup)

    assert len(sources["radarr_movie_coverage"]["via_bazarr_error"]) == 200
