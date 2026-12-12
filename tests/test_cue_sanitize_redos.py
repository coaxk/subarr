"""GHSA-ph8w-3jp4-fv54: linear-time cue sanitising and the existing-subtitle
audit off the event loop.

Edge cases (spec section 3), one test per case:
 1. 128 KB of "<script>" repeated: under 0.5 s, no < > { } in output.
 2. 128 KB of "<style>" repeated: as 1.
 3. 128 KB of "<": as 1.
 4. 128 KB of "{": as 1.
 5. 128 KB of "<script" repeated (no >): as 1.
 6. 128 KB of "<script><style>" repeated: as 1.
 7. 128 KB of "<a" repeated: as 1.
 8. 128 KB of "</script>" repeated: as 1.
 9. Unclosed element drops the rest of the cue.
10. Closed then unclosed element.
11. Case and whitespace in the close tag.
12. Mismatched close tag does not close.
13. \\b kept: "<scripts>" is not an active element.
14. Nested angles.
15. Nested braces.
16. Plain 128 KB of "a" is returned unchanged.
17. cue_preview of one 1 MB cue of "<": under 0.5 s, None or at most 160 chars.
18. cue_preview boundary at PREVIEW_INPUT_CAP.
19. First cue empty within the cap but with text past it is skipped.
20. run_existing_audit keeps the loop responsive (sleep in evaluate,
    read_text, make_preview: three tests).
21. An exception in read_text, evaluate, make_preview counts one error, records
    nothing for that file, and the next file is still recorded (three tests).
22. make_preview=None gives record preview=None.
23. ExistingAuditService.start() keeps the loop responsive while
    discover_external_srts sleeps.
"""

from __future__ import annotations

import asyncio
import time
import types

import pytest

from subarr import existing_audit as ea
from subarr import existing_audit_service as eas
from subarr.aftercare import AftercareEvaluation
from subarr.subtitle_sanitize import sanitize_cue_text

SIZE = 128 * 1024
LIMIT_S = 0.5
GAP_S = 0.15


def _repeat(unit: str) -> str:
    return (unit * (SIZE // len(unit) + 1))[:SIZE]


def _timed(fn, *args):
    t0 = time.perf_counter()
    out = fn(*args)
    return out, time.perf_counter() - t0


def _assert_fast_and_inert(unit: str) -> None:
    out, dt = _timed(sanitize_cue_text, _repeat(unit))
    assert dt < LIMIT_S
    assert not any(c in out for c in "<>{}")


@pytest.mark.parametrize(
    "unit",
    [
        "<script>",  # 1
        "<style>",  # 2
        "<",  # 3
        "{",  # 4
        "<script",  # 5
        "<script><style>",  # 6
        "<a",  # 7
        "</script>",  # 8
    ],
    ids=[f"case{i}" for i in range(1, 9)],
)
def test_hostile_input_is_fast_and_inert(unit):
    _assert_fast_and_inert(unit)


def test_case9_unclosed_element_drops_rest():
    assert sanitize_cue_text("Hello <script>alert(1)") == "Hello"
    assert sanitize_cue_text("Hi <style>body{}") == "Hi"


def test_case10_closed_then_unclosed():
    assert sanitize_cue_text("<script>a</script>b<script>c") == "b"


def test_case11_close_tag_case_and_whitespace():
    assert sanitize_cue_text("<SCRIPT type=x>bad</ScRiPt >ok") == "ok"


def test_case12_mismatched_close_does_not_close():
    assert sanitize_cue_text("<script>x</style>y") == ""


def test_case13_word_boundary_kept():
    assert sanitize_cue_text("<scripts>hi") == "hi"


def test_case14_nested_angles():
    out = sanitize_cue_text("<a<b>c>")
    assert "c" in out and "<" not in out and ">" not in out


def test_case15_nested_braces():
    out = sanitize_cue_text("{a{b}c}")
    assert "c" in out and "{" not in out and "}" not in out


def test_case16_plain_text_unchanged():
    text = "a" * SIZE
    assert sanitize_cue_text(text) == text
    assert len(text) == 131072


def _srt(*bodies: str) -> str:
    parts = []
    for i, body in enumerate(bodies, start=1):
        parts.append(f"{i}\n00:00:{i:02d},000 --> 00:00:{i + 1:02d},000\n{body}\n")
    return "\n".join(parts)


def test_case17_preview_of_hostile_megabyte_cue():
    srt = _srt("<" * (1024 * 1024))
    out, dt = _timed(ea.cue_preview, srt)
    assert dt < LIMIT_S
    assert out is None or len(out) <= 160


def test_case18_preview_boundary_at_cap():
    cap = ea.PREVIEW_INPUT_CAP
    assert cap == 4096
    exact = ea.cue_preview(_srt("a" * cap), limit=cap + 10)
    assert exact == "a" * cap
    over = ea.cue_preview(_srt("a" * (cap + 1)), limit=cap + 1)
    assert over == "a" * cap


def test_case19_cue_empty_within_cap_is_skipped():
    cap = ea.PREVIEW_INPUT_CAP
    first = ("<b>" * (cap // 3)) + "<" * (cap - 3 * (cap // 3)) + "past the cap"
    assert len(first) > cap
    assert ea.cue_preview(_srt(first, "Second cue")) == "Second cue"


# ---- runner / service -------------------------------------------------------


def _ev(flagged: bool = False) -> AftercareEvaluation:
    return AftercareEvaluation(composite=0.9, cue_count=10, flagged=flagged, readability=None, signals=None)


async def _probe(_p):
    return None


async def _max_gap_during(coro) -> float:
    """Run coro while a ticker records loop wake-ups; return the largest gap."""
    stamps: list[float] = []
    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            stamps.append(time.perf_counter())
            await asyncio.sleep(0.01)

    t = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    try:
        await coro
        stamps.append(time.perf_counter())
    finally:
        stop.set()
        await t
    return max(b - a for a, b in zip(stamps, stamps[1:], strict=False))


def _run_audit(paths, *, read_text, evaluate, make_preview, records):
    return ea.run_existing_audit(
        paths,
        generated_paths=set(),
        read_text=read_text,
        probe_duration=_probe,
        evaluate=evaluate,
        record=lambda **kw: records.append(kw),
        now=1.0,
        make_preview=make_preview,
    )


def _slow(fn_result):
    def f(*_a):
        time.sleep(0.3)
        return fn_result

    return f


@pytest.mark.asyncio
async def test_case20_loop_responsive_during_evaluate():
    records: list = []
    coro = _run_audit(
        ["/m/a.srt"],
        read_text=lambda p: "t",
        evaluate=_slow(_ev()),
        make_preview=lambda t: "p",
        records=records,
    )
    assert await _max_gap_during(coro) < GAP_S
    assert len(records) == 1


@pytest.mark.asyncio
async def test_case20_loop_responsive_during_read_text():
    records: list = []
    coro = _run_audit(
        ["/m/a.srt"],
        read_text=_slow("t"),
        evaluate=lambda t, d: _ev(),
        make_preview=lambda t: "p",
        records=records,
    )
    assert await _max_gap_during(coro) < GAP_S
    assert len(records) == 1


@pytest.mark.asyncio
async def test_case20_loop_responsive_during_make_preview():
    records: list = []
    coro = _run_audit(
        ["/m/a.srt"],
        read_text=lambda p: "t",
        evaluate=lambda t, d: _ev(),
        make_preview=_slow("p"),
        records=records,
    )
    assert await _max_gap_during(coro) < GAP_S
    assert len(records) == 1


async def _error_then_ok(*, bad: str):
    records: list = []

    def read_text(p):
        if bad == "read" and p == "/m/a.srt":
            raise OSError("boom")
        return p

    def evaluate(t, d):
        if bad == "evaluate" and t == "/m/a.srt":
            raise ValueError("boom")
        return _ev()

    def make_preview(t):
        if bad == "preview" and t == "/m/a.srt":
            raise RuntimeError("boom")
        return "p"

    summary = await _run_audit(
        ["/m/a.srt", "/m/b.srt"],
        read_text=read_text,
        evaluate=evaluate,
        make_preview=make_preview,
        records=records,
    )
    assert summary.errors == 1
    assert summary.scanned == 1
    assert [r["canonical_path"] for r in records] == ["/m/b.srt"]


@pytest.mark.asyncio
async def test_case21_read_text_exception_counts_error():
    await _error_then_ok(bad="read")


@pytest.mark.asyncio
async def test_case21_evaluate_exception_counts_error():
    await _error_then_ok(bad="evaluate")


@pytest.mark.asyncio
async def test_case21_make_preview_exception_counts_error():
    await _error_then_ok(bad="preview")


@pytest.mark.asyncio
async def test_case22_no_make_preview_records_none():
    records: list = []
    await _run_audit(
        ["/m/a.srt"],
        read_text=lambda p: "t",
        evaluate=lambda t, d: _ev(),
        make_preview=None,
        records=records,
    )
    assert len(records) == 1
    assert records[0]["preview"] is None


class _FakeStore:
    def __init__(self):
        self.records = []

    def record(self, **kw):
        self.records.append(kw)


class _FakeProvenance:
    def completed_paths_since(self, _since):
        return set()


@pytest.mark.asyncio
async def test_case23_service_discovery_off_the_loop(monkeypatch):
    def slow_discover(_roots):
        time.sleep(0.3)
        return []

    monkeypatch.setattr(eas, "discover_external_srts", slow_discover)
    svc = eas.ExistingAuditService(
        aftercare_store=_FakeStore(),
        provenance=_FakeProvenance(),
        libraries=[types.SimpleNamespace(fs_root="/nonexistent")],
        clock=lambda: 1.0,
    )

    async def start_and_finish():
        assert svc.start() is True
        await svc._task

    assert await _max_gap_during(start_and_finish()) < GAP_S
    assert svc.status()["running"] is False
    assert svc.status()["error"] is None
