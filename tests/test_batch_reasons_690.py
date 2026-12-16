"""#690: subgen /batch replies that explain themselves.

Edge cases:
1.  404 + {"files_found": 1, "walked": 0, ...} is a no-audio skip.
2.  404 + any files_found >= 1 with walked 0 is a no-audio skip.
3.  404 + files_found 0 stays EMPTY.
4.  404 + no files_found (older subgen) stays EMPTY.
5.  404 + non-dict / empty / raw-error / list / string bodies stay EMPTY and never raise.
6.  404 + bool files_found is not a count, stays EMPTY.
7.  404 + string files_found is not a count, stays EMPTY.
8.  404 + walked 1 stays EMPTY.
9.  404 + bool walked is not a count, stays EMPTY.
10. 200 + walked 0 stays EMPTY.
11. 400 + error text is shown.
12. 400 + error text is stripped.
13. 400 without a usable error string keeps the generic text.
14. 500 + error text is shown.
15. Long error text is capped at 300 characters.
16. 403 / 401 keep their existing texts.
17. 200 + walked > 0 and queued > 0 stays OK.
18. batch_reply_is_no_audio accepts int counts only and treats a missing walked as 0.
19. A no-audio SKIPPED chip does not touch the filesystem or call explain_skip.
20. The EMPTY chip still says file removed.
21. The ERROR chip still carries error text as detail.
22. An ordinary SKIPPED chip is unchanged.
"""

from subarr.routers import queue as q
from subarr.scan_runner import batch_reply_is_no_audio, classify_batch_outcome
from subarr.scan_store import (
    PATH_STATUS_EMPTY,
    PATH_STATUS_ERROR,
    PATH_STATUS_OK,
    PATH_STATUS_SKIPPED,
)

NO_AUDIO = "no audio: subgen found the file but it has no audio track"


def test_404_one_file_no_audio_is_skipped():
    assert classify_batch_outcome(404, {"files_found": 1, "walked": 0, "queued": 0}) == (
        PATH_STATUS_SKIPPED,
        NO_AUDIO,
    )


def test_404_two_files_walked_zero_is_skipped():
    assert classify_batch_outcome(404, {"files_found": 2, "walked": 0}) == (
        PATH_STATUS_SKIPPED,
        NO_AUDIO,
    )


def test_404_zero_files_is_empty():
    assert classify_batch_outcome(404, {"files_found": 0, "walked": 0, "errors": 1}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_404_older_subgen_without_files_found_is_empty():
    assert classify_batch_outcome(404, {"walked": 0}) == (PATH_STATUS_EMPTY, "")


def test_404_uninformative_bodies_are_empty():
    bodies = [None, {}, {"_raw": "Not Found"}, ["x"], "text"]
    for body in bodies:
        assert classify_batch_outcome(404, body) == (PATH_STATUS_EMPTY, "")


def test_404_bool_files_found_is_empty():
    assert classify_batch_outcome(404, {"files_found": True, "walked": 0}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_404_string_files_found_is_empty():
    assert classify_batch_outcome(404, {"files_found": "1", "walked": 0}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_404_walked_one_is_empty():
    assert classify_batch_outcome(404, {"files_found": 1, "walked": 1}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_404_bool_walked_is_empty():
    assert classify_batch_outcome(404, {"files_found": 1, "walked": False}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_200_walked_zero_is_empty():
    assert classify_batch_outcome(200, {"files_found": 1, "walked": 0}) == (
        PATH_STATUS_EMPTY,
        "",
    )


def test_400_shows_subgen_error():
    assert classify_batch_outcome(
        400, {"walked": 0, "error": "audio_language_override names no language"}
    ) == (
        PATH_STATUS_ERROR,
        "subgen answered 400: audio_language_override names no language",
    )


def test_400_strips_subgen_error():
    assert classify_batch_outcome(
        400, {"walked": 0, "error": "  task must be transcribe or translate  "}
    ) == (
        PATH_STATUS_ERROR,
        "subgen answered 400: task must be transcribe or translate",
    )


def test_400_without_usable_error_is_generic():
    bodies = [
        {"walked": 0},
        {"walked": 0, "error": ""},
        {"error": "   "},
        {"error": 5},
        None,
        {"_raw": "Bad Request"},
    ]
    for body in bodies:
        assert classify_batch_outcome(400, body) == (
            PATH_STATUS_ERROR,
            "unexpected subgen response: 400",
        )


def test_500_shows_subgen_error():
    assert classify_batch_outcome(500, {"error": "boom"}) == (
        PATH_STATUS_ERROR,
        "subgen answered 500: boom",
    )


def test_long_error_is_capped():
    assert classify_batch_outcome(422, {"error": "x" * 1000}) == (
        PATH_STATUS_ERROR,
        "subgen answered 422: " + "x" * 300,
    )


def test_403_and_401_texts_are_unchanged():
    status, error = classify_batch_outcome(403, {"error": "directory is outside the allowed media root"})
    assert status == PATH_STATUS_ERROR
    assert "SUBGEN_PATH_ALLOWLIST" in error
    status, error = classify_batch_outcome(401, {})
    assert status == PATH_STATUS_ERROR
    assert "check subgen auth" in error


def test_200_queued_is_ok():
    assert classify_batch_outcome(200, {"walked": 3, "queued": 2}) == (PATH_STATUS_OK, "")


def test_batch_reply_is_no_audio():
    assert batch_reply_is_no_audio({"files_found": 1, "walked": 0}) is True
    assert batch_reply_is_no_audio({"files_found": 3}) is True
    assert batch_reply_is_no_audio(None) is False
    assert batch_reply_is_no_audio([]) is False
    assert batch_reply_is_no_audio("x") is False
    assert batch_reply_is_no_audio({}) is False
    assert batch_reply_is_no_audio({"files_found": 0}) is False
    assert batch_reply_is_no_audio({"files_found": -1}) is False
    assert batch_reply_is_no_audio({"files_found": 1.0, "walked": 0}) is False
    assert batch_reply_is_no_audio({"files_found": 1, "walked": 2}) is False


def test_no_audio_chip_skips_filesystem_and_explain_skip(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("must not be called")

    monkeypatch.setattr(q, "_infer_skip_reason", boom)
    chip = q._path_outcome_chip(
        PATH_STATUS_SKIPPED,
        {"files_found": 1, "walked": 0},
        "no audio: ...",
        canonical_path="TV/Show/S01E01.mkv",
        explain_skip=boom,
    )
    assert chip == {
        "category": "skipped",
        "label": "no audio",
        "detail": "subgen found the file but it has no audio track, so there is nothing to transcribe.",
        "skip_reason": "no_audio",
    }


def test_empty_chip_still_says_file_removed():
    chip = q._path_outcome_chip(PATH_STATUS_EMPTY, {"files_found": 0, "walked": 0}, None)
    assert chip["label"] == "file removed"
    assert chip["skip_reason"] == "file_removed"


def test_error_chip_carries_error_text():
    chip = q._path_outcome_chip(PATH_STATUS_ERROR, {"walked": 0, "error": "x"}, "subgen answered 400: x")
    assert chip["category"] == "error"
    assert chip["label"] == "failed"
    assert chip["detail"] == "subgen answered 400: x"


def test_ordinary_skipped_chip_is_unchanged():
    body = {"walked": 1, "queued": 0, "skipped": 1, "skip_reasons": {"external_sub": 1}}
    chip = q._path_outcome_chip(PATH_STATUS_SKIPPED, body, "x")
    assert chip == {"category": "skipped", **q._explain_skip_reasons(body)}
