"""#684: GET /api/coverage hands its hide_via_bazarr parameter to the filter.

The filter itself is covered in test_plain_srt_via_bazarr_684.py. These tests
cover the endpoint wiring: the query parameter, its default, and both the
fresh-build path and the cached path.
"""

import httpx
import pytest


@pytest.fixture
def filter_calls(app_with_stub, monkeypatch):
    from subarr.routers import coverage as coverage_router

    calls = []
    real = coverage_router._apply_filters_and_pack

    def recorder(body, **kwargs):
        calls.append(kwargs)
        return real(body, **kwargs)

    monkeypatch.setattr(coverage_router, "_apply_filters_and_pack", recorder)
    return calls


def test_fresh_path_defaults_to_hiding(app_with_stub, filter_calls):
    r = app_with_stub.get("/api/coverage?fresh=true")
    assert r.status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is True
    assert r.json()["totals"]["via_bazarr"] == 0


def test_fresh_path_passes_false(app_with_stub, filter_calls):
    r = app_with_stub.get("/api/coverage?fresh=true&hide_via_bazarr=false")
    assert r.status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is False


def test_cached_path_passes_the_parameter(app_with_stub, filter_calls):
    assert app_with_stub.get("/api/coverage?fresh=true").status_code == 200
    cache = app_with_stub.app.state.coverage_cache
    assert cache.get_cached() is not None
    filter_calls.clear()

    assert app_with_stub.get("/api/coverage?hide_via_bazarr=false").status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is False
    assert app_with_stub.get("/api/coverage").status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is True


def test_cached_path_shows_and_hides_a_marked_row(app_with_stub):
    assert app_with_stub.get("/api/coverage?fresh=true").status_code == 200
    snap = app_with_stub.app.state.coverage_cache.get_cached()
    snap.items.append(
        {
            "media_type": "movie",
            "title": "Movie A (2001)",
            "canonical_path": "Movies/Movie A (2001)",
            "verification_state": "verified",
            "via_bazarr": True,
            "sidecar_no_lang": ["Movie A (2001).srt"],
        }
    )

    hidden = app_with_stub.get("/api/coverage").json()
    assert "Movie A (2001)" not in [i["title"] for i in hidden["items"]]
    assert hidden["totals"]["via_bazarr"] == 1
    assert hidden["totals"]["suppressed_by_via_bazarr"] == 1

    shown = app_with_stub.get("/api/coverage?hide_via_bazarr=false").json()
    assert "Movie A (2001)" in [i["title"] for i in shown["items"]]
    assert shown["totals"]["via_bazarr"] == 1
    assert shown["totals"]["suppressed_by_via_bazarr"] == 0


def test_fallback_path_passes_the_parameter(app_with_stub, filter_calls):
    app_with_stub.app.state.coverage_cache = None

    assert app_with_stub.get("/api/coverage?hide_via_bazarr=false").status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is False
    assert app_with_stub.get("/api/coverage").status_code == 200
    assert filter_calls[-1]["hide_via_bazarr"] is True


# ── end to end: the real BazarrClient on a mock transport, real files ──

_SRT_TEXT = "1\n00:00:01,000 --> 00:00:02,000\nhi\n"
_SRT_SIZE = len(_SRT_TEXT.encode("utf-8"))
_TITLES = {7: "Movie A (2001)", 8: "Movie B (2002)"}
_BAZARR_LANG = {7: ("en", "English"), 8: ("he", "Hebrew")}
_movie_lookups: list[list[str]] = []


def _radarr_e2e(req: httpx.Request) -> httpx.Response:
    p = req.url.path
    if p == "/api/v3/movie":
        return httpx.Response(
            200,
            json=[
                {
                    "id": rid,
                    "title": t,
                    "hasFile": True,
                    "monitored": True,
                    "path": f"/data/Media/Movies/{t}",
                    "movieFile": {"path": f"/data/Media/Movies/{t}/{t}.mkv"},
                    "originalLanguage": {"name": "French"},
                    "tags": [],
                }
                for rid, t in _TITLES.items()
            ],
        )
    if p == "/api/v3/tag":
        return httpx.Response(200, json=[])
    if p == "/api/v3/system/status":
        return httpx.Response(200, json={"version": "5.0.0"})
    return httpx.Response(200, json={"records": [], "totalRecords": 0})


def _bazarr_e2e(req: httpx.Request) -> httpx.Response:
    p = req.url.path
    if p == "/api/movies":
        ids = req.url.params.get_list("radarrid[]")
        _movie_lookups.append(ids)
        data = []
        for rid in (int(x) for x in ids):
            t = _TITLES[rid]
            code2, name = _BAZARR_LANG[rid]
            data.append(
                {
                    "radarrId": rid,
                    "missing_subtitles": [],
                    "subtitles": [
                        {
                            "code2": code2,
                            "name": name,
                            "forced": False,
                            "hi": False,
                            # Bazarr sees the library under another mount than subarr does.
                            "path": f"/movies/{t}/{t}.srt",
                            "file_size": _SRT_SIZE,
                        }
                    ],
                }
            )
        return httpx.Response(200, json={"data": data, "total": len(data)})
    if p == "/api/system/status":
        return httpx.Response(200, json={"data": {"bazarr_version": "1.6.2"}})
    return httpx.Response(200, json={"data": [], "total": 0})


@pytest.mark.integrations_stub(bazarr_handler=_bazarr_e2e, radarr_handler=_radarr_e2e)
def test_fresh_build_asks_bazarr_marks_the_row_and_the_default_read_hides_it(app_with_stub, media_root):
    from subarr.media_probe import AudioStream, ProbeResult

    _movie_lookups.clear()
    for t in _TITLES.values():
        d = media_root / "Movies" / t
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{t}.mkv").write_bytes(b"")
        (d / f"{t}.srt").write_bytes(_SRT_TEXT.encode("utf-8"))
        rel = f"Movies/{t}/{t}.mkv"
        app_with_stub.app.state.probe_store.upsert(
            canonical_path=rel,
            mtime=1.0,
            size=1,
            result=ProbeResult(
                canonical_path=rel,
                audio=[AudioStream(index=0, language="fra", codec="aac", title=None, default=True)],
                subtitles=[],
            ),
        )

    shown = app_with_stub.get("/api/coverage?fresh=true&hide_via_bazarr=false").json()
    rows = {i["title"]: i for i in shown["items"]}
    # The boot warm-up build and the eager-probe refresh can run while the
    # files are being seeded and ask for fewer ids; this build sees both rows.
    assert ["7", "8"] in _movie_lookups
    assert rows["Movie A (2001)"]["via_bazarr"] is True
    assert rows["Movie B (2002)"]["via_bazarr"] is False
    assert rows["Movie B (2002)"]["sidecar_bazarr_lang"] == {"code2": "he", "name": "Hebrew"}
    assert shown["totals"]["via_bazarr"] == 1
    assert shown["sources"]["radarr_movie_coverage"]["via_bazarr"] == 1

    hidden = app_with_stub.get("/api/coverage").json()
    titles = [i["title"] for i in hidden["items"]]
    assert "Movie A (2001)" not in titles
    assert "Movie B (2002)" in titles
    assert hidden["totals"]["suppressed_by_via_bazarr"] == 1
