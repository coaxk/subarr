"""#674 / #679: the subgen completion webhook over a multi-worker pool.

Edge cases covered (each test pins one rule of the task brief):
14. two-worker webhook with no sidecar on disk leaves the ledger row open,
    matched 0, and cancels nothing;
15. a w2-owned row reached from primary's prefix space and from w2's prefix
    space: first call completes it (written, matched 1), second is matched 0;
16. two workers sharing prefix /media map one file to the same canonical
    (de-duplicated) and complete the single open row;
17. two open rows for different canonicals both matching the file -> matched 0,
    exactly one "open candidate" INFO line, nothing completed;
18. duplicate cancel: queued on w2 -> exactly one POST /queue/cancel; processing
    -> none; w2 caps queue_cancel False -> none; cancel 500 -> still 200 matched 1;
19. webhook disabled setting -> today's response unchanged in a two-worker app;
20. one-worker app with no sidecar still completes as today (matched 1).
"""

from __future__ import annotations

import logging

import httpx
from pool_helpers import make_pool, ok_handler

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHi.\n\n"


def _worker(wid, **kw):
    from subarr.subgen_workers import Worker

    return Worker(wid, wid, f"http://{wid}:9000", **kw)


def _handler(cancel_handler=None):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/queue/cancel":
            if cancel_handler is not None:
                return cancel_handler(req)
            return httpx.Response(200, json={"cancelled": True})
        return base(req)

    return handler


def _two_worker_pool(*, w2_overrides=None, w2_cancel_handler=None):
    return make_pool(
        {
            "primary": (
                _worker("primary"),
                _handler(),
            ),
            "w2": (
                _worker("w2", path_overrides=w2_overrides or {}),
                _handler(cancel_handler=w2_cancel_handler),
            ),
        }
    )


def _plant(rel, *, srt=False):
    from subarr.config import settings

    video = settings.media_root / rel
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"")
    for old in video.parent.iterdir():
        if old.name.startswith(video.stem + ".") and old.name.endswith(".srt"):
            old.unlink()
    if srt:
        (video.parent / f"{video.stem}.en.srt").write_text(SRT, encoding="utf-8")
    return video


def _install_pool(app_with_stub, *, w2_overrides=None, w2_cancel_handler=None):
    pool, requests = _two_worker_pool(w2_overrides=w2_overrides, w2_cancel_handler=w2_cancel_handler)
    app_with_stub.app.state.subgen = pool
    return pool, requests


def _set_w2_caps(pool, **changes):
    import dataclasses

    caps = dataclasses.replace(pool.caps("w2"), **changes)
    pool.health.record_probe("w2", caps)


def _close(app_with_stub, pool):
    app_with_stub.portal.call(pool.aclose)


# ── 14-17: candidate resolution + sidecar requirement ────────────────


def test_14_no_sidecar_leaves_row_open_and_cancels_nothing(app_with_stub):
    app = app_with_stub.app
    pool, requests = _install_pool(app_with_stub)
    _set_w2_caps(pool, queue_cancel=True)  # capability present: still no cancel
    canonical = "TV/W14/Show.mkv"
    _plant(canonical, srt=False)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
    app.state.watcher._last_queues = {"w2": {"queued": [{"path": "/media/" + canonical}]}}

    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] is True
    assert body["matched"] == 0
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is None
    assert rows[0].outcome is None
    cancel_posts = [q for q in requests["w2"] if q.method == "POST" and q.url.path == "/queue/cancel"]
    assert cancel_posts == []
    _close(app_with_stub, pool)


def test_15_w2_row_reached_from_both_prefix_spaces(app_with_stub):
    app = app_with_stub.app
    pool, _requests = _install_pool(app_with_stub, w2_overrides={"": "/d"})
    canonical = "TV/W15/Show.mkv"
    _plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")

    # First webhook arrives in primary's prefix space (/media).
    r1 = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r1.status_code == 200
    assert r1.json()["matched"] == 1
    assert r1.json()["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is not None
    assert rows[0].outcome == "written"

    # Second arrives in w2's prefix space (/d): the same canonical is closed.
    r2 = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/d/" + canonical},
    )
    assert r2.status_code == 200
    assert r2.json()["matched"] == 0
    assert r2.json()["canonical_path"] == canonical

    # And the very first file was only visible to primary (not w2), so the
    # row completed exactly once via the w2-owned entry.
    assert len(app.state.provenance.query_by_path(canonical)) == 1
    _close(app_with_stub, pool)


def test_16_two_workers_shared_prefix_dedupe_one_open_row(app_with_stub):
    app = app_with_stub.app
    pool, _requests = _install_pool(app_with_stub)
    canonical = "TV/W16/Show.mkv"
    _plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s")

    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] == 1
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is not None
    assert rows[0].outcome == "written"
    _close(app_with_stub, pool)


def test_17_two_open_candidates_ambiguous_matched_zero_one_info(app_with_stub, caplog):
    app = app_with_stub.app
    # primary sees /media -> w2/TV/...; w2's nested /media/w2 -> TV/...
    pool, _requests = _install_pool(app_with_stub, w2_overrides={"": "/media/w2"})
    c_primary = "w2/TV/W17/Show.mkv"
    c_w2 = "TV/W17/Show.mkv"
    app.state.provenance.record(canonical_path=c_primary, scan_id="s")
    app.state.provenance.record(canonical_path=c_w2, scan_id="s")
    _plant(c_w2, srt=True)
    file_path = "/media/w2/TV/W17/Show.mkv"

    with caplog.at_level(logging.INFO):
        r = app_with_stub.post(
            "/api/subgen/webhook/completed",
            json={"event": "transcribed", "file": file_path},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] == 0
    assert body["canonical_path"] == c_primary
    for canonical in (c_primary, c_w2):
        rows = app.state.provenance.query_by_path(canonical)
        assert rows[0].completed_at is None
        assert rows[0].outcome is None
    info = [rec for rec in caplog.records if rec.levelno == logging.INFO and "open candidate" in rec.message]
    assert len(info) == 1
    assert file_path in info[0].message
    _close(app_with_stub, pool)


# ── 18: duplicate cancel ────────────────────────────────────────────


def test_18_duplicate_cancel_rules(app_with_stub):
    app = app_with_stub.app

    def cancel_handler(req: httpx.Request) -> httpx.Response:
        if "failcancel" in (req.url.params.get("path") or ""):
            return httpx.Response(500, json={"detail": "cancel failed"})
        return httpx.Response(200, json={"cancelled": True})

    pool, requests = _install_pool(
        app_with_stub,
        w2_overrides={"": "/d"},
        w2_cancel_handler=cancel_handler,
    )
    watcher = app.state.watcher

    def cancels_for(path: str):
        return [
            q
            for q in requests["w2"]
            if q.method == "POST" and q.url.path == "/queue/cancel" and q.url.params.get("path") == path
        ]

    def run(canonical: str, *, last_queue: dict):
        _plant(canonical, srt=True)
        app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
        watcher._last_queues = {"w2": last_queue}
        return app_with_stub.post(
            "/api/subgen/webhook/completed",
            json={"event": "transcribed", "file": "/d/" + canonical},
        )

    # (a) queued on w2 (and queue_cancel advertised) -> exactly one cancel.
    c1 = "TV/W18/queued.mkv"
    p1 = "/d/" + c1
    _set_w2_caps(pool, queue_cancel=True)
    r = run(c1, last_queue={"queued": [{"path": p1}], "processing": []})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert len(cancels_for(p1)) == 1

    # (b) listed as processing -> no cancel.
    c2 = "TV/W18/proc.mkv"
    p2 = "/d/" + c2
    _set_w2_caps(pool, queue_cancel=True)
    r = run(c2, last_queue={"queued": [], "processing": [{"path": p2}]})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert cancels_for(p2) == []

    # (c) queue_cancel capability False -> no cancel.
    c3 = "TV/W18/nocap.mkv"
    p3 = "/d/" + c3
    _set_w2_caps(pool, queue_cancel=False)
    r = run(c3, last_queue={"queued": [{"path": p3}], "processing": []})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert cancels_for(p3) == []

    # (d) cancel returns 500 -> response still 200 with matched 1, one attempt.
    c4 = "TV/W18/failcancel.mkv"
    p4 = "/d/" + c4
    _set_w2_caps(pool, queue_cancel=True)
    r = run(c4, last_queue={"queued": [{"path": p4}], "processing": []})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert len(cancels_for(p4)) == 1
    _close(app_with_stub, pool)


# ── 19-20: disabled setting + single-worker identity ────────────────


def test_19_webhook_disabled_unchanged_in_two_worker_app(app_with_stub, monkeypatch):
    app = app_with_stub.app
    pool, _requests = _install_pool(app_with_stub)
    canonical = "TV/W19/Show.mkv"
    _plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s")

    monkeypatch.setenv("SUBARR_SUBGEN_WEBHOOK_ENABLED", "0")
    from subarr import config

    monkeypatch.setattr(config, "settings", config.load())

    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r.status_code == 200
    assert r.json() == {"accepted": False, "reason": "webhook disabled", "matched": 0}
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is None
    _close(app_with_stub, pool)


def test_20_one_worker_app_without_sidecar_completes_as_today(app_with_stub):
    app = app_with_stub.app
    assert app.state.subgen.multi() is False
    canonical = "TV/W20/Show.mkv"
    _plant(canonical, srt=False)
    app.state.provenance.record(canonical_path=canonical, scan_id="s")

    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/media/" + canonical},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] is True
    assert body["matched"] == 1
    assert body["canonical_path"] == canonical
    rows = app.state.provenance.query_by_path(canonical)
    assert rows[0].completed_at is not None
    assert rows[0].outcome is None  # today's complete_by_canonical: no outcome


# ── review pins (diffmut survivors of the builder run) ──────────────


def _cancels(requests, wid):
    return [q for q in requests[wid] if q.method == "POST" and q.url.path == "/queue/cancel"]


def test_pin_unknown_caps_never_cancel(app_with_stub, monkeypatch):
    app = app_with_stub.app
    pool, requests = _install_pool(app_with_stub, w2_overrides={"": "/d"})
    canonical = "TV/PIN/nocaps.mkv"
    _plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
    app.state.watcher._last_queues = {"w2": {"queued": [{"path": "/d/" + canonical}]}}
    monkeypatch.setattr(pool, "caps", lambda wid: None)

    r = app_with_stub.post("/api/subgen/webhook/completed", json={"event": "t", "file": "/d/" + canonical})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert _cancels(requests, "w2") == []
    _close(app_with_stub, pool)


def test_pin_worker_without_cancel_cap_does_not_stop_the_next(app_with_stub):
    import dataclasses

    app = app_with_stub.app
    pool, requests = _install_pool(app_with_stub, w2_overrides={"": "/d"})
    pool.health.record_probe("primary", dataclasses.replace(pool.caps("primary"), queue_cancel=False))
    _set_w2_caps(pool, queue_cancel=True)
    canonical = "TV/PIN/both.mkv"
    _plant(canonical, srt=True)
    app.state.provenance.record(canonical_path=canonical, scan_id="s", worker_id="w2")
    app.state.watcher._last_queues = {
        "primary": {"queued": [{"path": "/media/" + canonical}]},
        "w2": {"queued": [{"path": "/d/" + canonical}]},
    }

    r = app_with_stub.post("/api/subgen/webhook/completed", json={"event": "t", "file": "/d/" + canonical})
    assert r.status_code == 200 and r.json()["matched"] == 1
    assert _cancels(requests, "primary") == []
    assert len(_cancels(requests, "w2")) == 1
    _close(app_with_stub, pool)


def test_pin_unmatched_file_falls_back_to_stripped_path_and_echoes_event(app_with_stub):
    pool, _requests = _install_pool(app_with_stub, w2_overrides={"": "/d"})
    r = app_with_stub.post(
        "/api/subgen/webhook/completed",
        json={"event": "transcribed", "file": "/nowhere/x.mkv"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "accepted": True,
        "canonical_path": "nowhere/x.mkv",
        "event": "transcribed",
        "matched": 0,
    }
    _close(app_with_stub, pool)
