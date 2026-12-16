"""GHSA-ph8w-3jp4-fv54: linear-time stem and tag stripping."""

from __future__ import annotations

import random
import re
import time

import pytest

from subarr.enrichment import _bare_token
from subarr.sidecar_scanner import (
    _LANG_SUFFIX_RE,
    _classify_one,
    _normalise_stem,
)

# A literal copy, not an import, so this file also runs against the code
# before the change and the timing cases can be seen failing there.
_LANG_ALTERNATIVES = (
    "en|eng|english|fre|fr|fra|ja|jpn|ko|kor|zh|chi|cmn|"
    "es|spa|de|ger|deu|it|ita|pt|por|ru|rus|hi|hin|ar|ara|"
    "forced|sdh|cc"
)


def _old_normalise_stem(stem: str) -> str:
    lower = stem.lower()
    while True:
        stripped = _LANG_SUFFIX_RE.sub("", lower)
        if stripped == lower:
            break
        lower = stripped
    return re.sub(r"[^a-z0-9]+", " ", lower).strip()


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.en", "movie"),
    ],
)
def test_case_1_single_language_tag(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.en.forced", "movie"),
    ],
)
def test_case_2_two_language_tags(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("Movie.EN.SDH", "movie"),
    ],
)
def test_case_3_tags_are_case_insensitive(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.eneng", "movie"),
    ],
)
def test_case_4_several_alternatives_in_one_segment(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.srt.en", "movie srt"),
    ],
)
def test_case_5_stops_at_first_non_tag_segment(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie", "movie"),
        ("en", "en"),
    ],
)
def test_case_6_no_dot_is_never_stripped(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        (".en", ""),
    ],
)
def test_case_7_whole_stem_is_a_tag(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.en.", "movie en"),
    ],
)
def test_case_8_empty_last_segment_is_not_a_tag(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.x", "movie x"),
        ("movie.e", "movie e"),
    ],
)
def test_case_9_partial_alternative_is_not_a_tag(stem, expected):
    assert _normalise_stem(stem) == expected


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("movie.EN.x.en", "movie en x"),
    ],
)
def test_case_10_strips_from_the_right_until_a_non_tag(stem, expected):
    assert _normalise_stem(stem) == expected


_CASE_INPUTS = [
    "movie.en",
    "movie.en.forced",
    "Movie.EN.SDH",
    "movie.eneng",
    "movie.srt.en",
    "movie",
    "en",
    ".en",
    "movie.en.",
    "movie.x",
    "movie.e",
    "movie.EN.x.en",
]

_EXTRA_TOKENS = [
    "",
    "x",
    "EN",
    "Forced",
    "enen",
    "eneng",
    "1080p",
    "e",
    "-",
    " ",
    "..",
    "en-us",
    "İ",
]


def _deterministic_corpus() -> list[str]:
    rng = random.Random(1)
    tokens = _LANG_ALTERNATIVES.split("|") + _EXTRA_TOKENS
    corpus = list(_CASE_INPUTS)
    for _ in range(5000):
        n_parts = rng.randrange(0, 9)
        parts = []
        for _ in range(n_parts):
            token = rng.choice(tokens)
            prefix = "." if rng.random() < 0.5 else ""
            parts.append(prefix + token)
        corpus.append("".join(parts))
    return corpus


def test_case_11_differential_against_old_implementation():
    for stem in _deterministic_corpus():
        assert _normalise_stem(stem) == _old_normalise_stem(stem), stem


def test_case_12_linear_time_on_many_language_tags():
    start = time.perf_counter()
    result = _normalise_stem("a" + ".en" * 3000)
    elapsed = time.perf_counter() - start
    assert result == "a"
    assert elapsed < 0.5


def test_case_13_suffix_pattern_is_unchanged():
    assert (
        _LANG_SUFFIX_RE.pattern == r"\.(en|eng|english|fre|fr|fra|ja|jpn|ko|kor|zh|chi|cmn|"
        r"es|spa|de|ger|deu|it|ita|pt|por|ru|rus|hi|hin|ar|ara|"
        r"forced|sdh|cc)+$"
    )
    assert _LANG_SUFFIX_RE.flags & re.IGNORECASE


def _write_file(dir_path, name: str, content: bytes) -> None:
    (dir_path / name).write_bytes(content)


def test_case_14_classify_one_unchanged(tmp_path):
    exact_dir = tmp_path / "exact"
    exact_dir.mkdir()
    _write_file(exact_dir, "movie.en.mkv", b"\x00" * 16)
    _write_file(exact_dir, "movie.en.forced.srt", b"1\n")
    assert _classify_one(exact_dir / "movie.en.forced.srt", 0.8) is None

    loose_dir = tmp_path / "loose"
    loose_dir.mkdir()
    _write_file(loose_dir, "movie.mkv", b"\x00" * 16)
    _write_file(loose_dir, "movie.en.forced.srt", b"1\n")
    mismatch = _classify_one(loose_dir / "movie.en.forced.srt", 0.8)
    assert mismatch is not None
    assert mismatch.reason == "trailing-tag"
    assert mismatch.suggested_rename_to.endswith("movie.forced.srt")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<a<b>en", None),
    ],
)
def test_case_15_unbalanced_open_angle_before_tag(text, expected):
    assert _bare_token(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<<b>en", None),
    ],
)
def test_case_16_double_open_angle_before_tag(text, expected):
    assert _bare_token(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<b>en</b>", "en"),
        ("es</th>\n", "es"),
        ("<>en", "en"),
    ],
)
def test_case_17_balanced_tags_are_unchanged(text, expected):
    assert _bare_token(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<en", None),
        ("en>", None),
    ],
)
def test_case_18_unbalanced_angles_are_unchanged(text, expected):
    assert _bare_token(text) is expected


def test_case_19_linear_time_on_many_open_angles():
    start = time.perf_counter()
    result = _bare_token("<a" * 32768)
    elapsed = time.perf_counter() - start
    assert result is None
    assert elapsed < 0.25
