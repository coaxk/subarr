"""#684: GET /api/coverage hands its hide_via_bazarr parameter to the filter.

The filter itself is covered in test_plain_srt_via_bazarr_684.py. These tests
cover the endpoint wiring: the query parameter, its default, and both the
fresh-build path and the cached path.
"""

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
