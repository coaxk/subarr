"""#674 / #679: the completion watcher over a multi-worker subgen pool.

Edge cases covered (each test pins one rule of the task brief):
1.  an entry is judged against the queue of the worker that owns it (w2's
    queue, not primary's, decides an owned entry);
2.  a worker whose /queue read fails skips only its own entries (no verdict),
    while a primary entry in the same pass still completes;
3.  a worker marked unreachable (consecutive_unreachable >= 2) is skipped by
    queue_all(skip_unreachable=True);
4.  a NULL worker_id entry reads the primary worker's queue;
5.  the compat check uses the OWNER's caps (w2 reachable, has_queue False),
    and the warning is logged once per worker across passes;
6.  a boot generation bump blocks a no_output verdict (arbiter owns it);
7.  an arbitrated entry with a sidecar on disk completes as written;
8.  unchanged generation: 119 s old waits, 120 s old is no_output;
9.  a disabled or removed owner closes only on an actual sidecar, never
    no_output;
10. one entry raising does not stop the next entry completing;
11. queued_duplicates reads only "queued" (not "processing"), in pool order,
    and is empty for a non-pool subgen;
12. single-worker byte identity: a queue()-only fake gets queue() with no
    arguments; a one-worker make_pool never calls queue_all;
13. complete_by_canonical default still completes without a sidecar;
    require_sidecar=True completes only with one (outcome written).
"""

from __future__ import annotations

import logging
import sqlite3
import time

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

SRT = "1\n00:00:01,000 --> 00:00:02,000\nHi.\n\n"


# ── helpers ─────────────────────────────────────────────────────────


def _q(queued=(), processing=()):
    return {
        "queued": [{"path": p} for p in queued],
        "processing": [{"path": p} for p in processing],
        "queued_count": len(queued),
        "processing_count": len(processing),
    }


def _state(queued=(), processing=(), *, fail=False):
    return {"queue": _q(queued, processing), "fail": fail}


def _handler(state):
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/queue":
            if state.get("fail"):
                return httpx.Response(500, json={"detail": "queue read failed"})
            return httpx.Response(200, json=state["queue"])
        return base(req)

    return handler


def _worker(wid, **kw):
    from subarr.subgen_workers import Worker

    return Worker(wid, wid, f"http://{wid}:9000", **kw)


def _two_worker_pool(*, primary_state=None, w2_state=None, w2_overrides=None, extra=()):
    specs = {
        "primary": (_worker("primary"), _handler(primary_state or _state())),
        "w2": (
            _worker("w2", path_overrides=w2_overrides or {}),
            _handler(w2_state or _state()),
        ),
    }
    for wid, state, kw in extra:
        specs[wid] = (_worker(wid, **kw), _handler(state))
    return make_pool(specs)


def _ledger(tmp_path, name="prov.db"):
    from subarr.migrate import run_migrations
    from subarr.provenance import ProvenanceStore

    db = tmp_path / name
    run_migrations(db)
    return ProvenanceStore(db), db


def _row(db, ledger_id):
    con = sqlite3.connect(str(db))
    r = con.execute("SELECT completed_at, outcome FROM subs_generated WHERE id = ?", (ledger_id,)).fetchone()
    con.close()
    return r


def _age(db, ledger_id, seconds):
    con = sqlite3.connect(str(db))
    con.execute(
        "UPDATE subs_generated SET queued_at = ? WHERE id = ?",
        (time.time() - seconds, ledger_id),
    )
    con.commit()
    con.close()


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


def _watcher(prov, subgen=None, *, generations=None, worker_caps_provider=None, caps_provider=None):
    from subarr.completion_watcher import CompletionWatcher

    w = CompletionWatcher(
        subgen=subgen,
        provenance=prov,
        caps_provider=caps_provider or (lambda: None),
        generations=generations,
        worker_caps_provider=worker_caps_provider,
    )
    w._run_retime = lambda entry: None
    w._run_aftercare = lambda entry: None
    w._maybe_forced_segment = lambda entry: None

    async def _no_upload(entry):
        return False

    async def _noop(*args, **kwargs):
        return None

    w._try_upload_to_bazarr = _no_upload
    w._trigger_bazarr_scan = _noop
    w._maybe_plex_partial_scan = _noop
    return w


def _gens(db):
    from subarr.subgen_generations import GenerationStore

    return GenerationStore(db)


# ── 1-4: per-owner queue routing ────────────────────────────────────


@pytest.mark.asyncio
async def test_1_entry_owner_queue_is_what_counts(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    listed_by_primary = "TV/W/a.mkv"
    listed_by_w2 = "TV/W/b.mkv"
    _plant(listed_by_primary, srt=True)
    _plant(listed_by_w2, srt=True)
    la = prov.record(canonical_path=listed_by_primary, scan_id="s", worker_id="w2")
    lb = prov.record(canonical_path=listed_by_w2, scan_id="s", worker_id="w2")

    pool, _requests = _two_worker_pool(
        primary_state=_state(queued=["/media/TV/W/a.mkv"]),
        w2_state=_state(queued=["/media/TV/W/b.mkv"]),
    )
    w = _watcher(prov, pool)
    await w._pass_pending()

    # a is listed only by primary; the w2-owned entry completes.
    assert _row(db, la)[0] is not None
    assert _row(db, la)[1] == "written"
    # b is listed by w2 (its owner): still in flight.
    assert _row(db, lb) == (None, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_2_unreadable_owner_skips_only_its_entries(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    p = "TV/W/p.mkv"
    w2_path = "TV/W/w.mkv"
    _plant(p, srt=True)
    _plant(w2_path, srt=False)
    lp = prov.record(canonical_path=p, scan_id="s", worker_id=None)
    lw = prov.record(canonical_path=w2_path, scan_id="s", worker_id="w2")
    _age(db, lw, 600)  # old enough that a verdict would be no_output

    pool, _requests = _two_worker_pool(primary_state=_state(), w2_state=_state(fail=True))
    w = _watcher(prov, pool)
    await w._pass_pending()

    assert _row(db, lp)[0] is not None
    assert _row(db, lp)[1] == "written"
    # w2's queue failed: its entry is skipped, no verdict is recorded.
    assert _row(db, lw) == (None, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_3_unreachable_owner_skipped_by_queue_all(subarr_env, tmp_path):
    from subarr.subgen_client import SubgenCapabilities

    prov, db = _ledger(tmp_path)
    p = "TV/W/p.mkv"
    u = "TV/W/u.mkv"
    _plant(p, srt=True)
    _plant(u, srt=False)
    lp = prov.record(canonical_path=p, scan_id="s", worker_id=None)
    lu = prov.record(canonical_path=u, scan_id="s", worker_id="w2")
    _age(db, lu, 600)

    pool, requests = _two_worker_pool(
        primary_state=_state(),
        w2_state=_state(queued=["/media/TV/W/u.mkv"]),
    )
    pool.health.record_probe("w2", SubgenCapabilities.unreachable())
    pool.health.record_probe("w2", SubgenCapabilities.unreachable())
    assert pool.health.get("w2").consecutive_unreachable >= 2

    w = _watcher(prov, pool)
    await w._pass_pending()

    assert _row(db, lp)[0] is not None
    assert _row(db, lu) == (None, None)
    # queue_all(skip_unreachable=True) never asked w2 for its queue.
    assert not [r for r in requests["w2"] if r.url.path == "/queue"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_4_null_worker_entry_reads_primary_queue(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    in_primary = "TV/W/p.mkv"
    only_in_w2 = "TV/W/other.mkv"
    _plant(in_primary, srt=True)
    _plant(only_in_w2, srt=True)
    la = prov.record(canonical_path=in_primary, scan_id="s", worker_id=None)
    lb = prov.record(canonical_path=only_in_w2, scan_id="s", worker_id=None)

    pool, _requests = _two_worker_pool(
        primary_state=_state(queued=["/media/TV/W/p.mkv"]),
        w2_state=_state(queued=["/media/TV/W/other.mkv"]),
    )
    w = _watcher(prov, pool)
    await w._pass_pending()

    # Listed in primary's queue -> in flight.
    assert _row(db, la) == (None, None)
    # Listed only in w2's queue: a NULL owner reads primary, so it completes.
    assert _row(db, lb)[0] is not None
    assert _row(db, lb)[1] == "written"
    await pool.aclose()


# ── 5: per-owner compat caps ────────────────────────────────────────


@pytest.mark.asyncio
async def test_5_compat_check_uses_owner_caps_and_warns_once(subarr_env, tmp_path, caplog):
    import dataclasses

    prov, db = _ledger(tmp_path)
    p = "TV/W/p.mkv"
    c = "TV/W/compat.mkv"
    _plant(p, srt=True)
    _plant(c, srt=False)
    lp = prov.record(canonical_path=p, scan_id="s", worker_id=None)
    lc = prov.record(canonical_path=c, scan_id="s", worker_id="w2")
    _age(db, lc, 600)

    pool, _requests = _two_worker_pool(
        primary_state=_state(queued=["/media/TV/W/p.mkv"]),
        w2_state=_state(queued=["/media/TV/W/compat.mkv"]),
    )
    no_queue = dataclasses.replace(pool.caps("w2"), has_queue=False)
    pool.health.record_probe("w2", no_queue)

    seen: list[str] = []

    def caps_provider(wid):
        seen.append(wid)
        return pool.caps(wid)

    w = _watcher(prov, pool, worker_caps_provider=caps_provider)
    with caplog.at_level(logging.WARNING):
        await w._pass_pending()
        await w._pass_pending()

    # Primary entry was listed in primary's queue; still in flight.
    assert _row(db, lp) == (None, None)
    # w2 has no /queue: its entry is skipped, never no_output.
    assert _row(db, lc) == (None, None)
    assert set(seen) == {"primary", "w2"}
    warnings = [r for r in caplog.records if "no /queue endpoint" in r.message and "w2" in r.message]
    assert len(warnings) == 1
    await pool.aclose()


# ── 6-8: generations / arbitration ──────────────────────────────────


@pytest.mark.asyncio
async def test_6_boot_bump_blocks_no_output(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    rel = "TV/W/arb.mkv"
    _plant(rel, srt=False)
    lid = prov.record(canonical_path=rel, scan_id="s", worker_id="w2", submitted_generation=0)
    _age(db, lid, 200)
    pool, _requests = _two_worker_pool()
    gens = _gens(db)
    gens.bump_all(["primary", "w2"])

    w = _watcher(prov, pool, generations=gens)
    await w._pass_pending()

    # Arbitrated, no sidecar: the arbiter owns it, never no_output.
    assert _row(db, lid) == (None, None)
    await pool.aclose()
    gens.close()


@pytest.mark.asyncio
async def test_7_arbitrated_entry_with_sidecar_completes_written(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    rel = "TV/W/arb_srt.mkv"
    _plant(rel, srt=True)
    lid = prov.record(canonical_path=rel, scan_id="s", worker_id="w2", submitted_generation=0)
    _age(db, lid, 200)
    pool, _requests = _two_worker_pool()
    gens = _gens(db)
    gens.bump_all(["primary", "w2"])

    w = _watcher(prov, pool, generations=gens)
    await w._pass_pending()

    assert _row(db, lid)[0] is not None
    assert _row(db, lid)[1] == "written"
    await pool.aclose()
    gens.close()


@pytest.mark.asyncio
async def test_8_unchanged_generation_waits_then_no_output(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    young = "TV/W/young.mkv"
    old = "TV/W/old.mkv"
    _plant(young, srt=False)
    _plant(old, srt=False)
    pool, _requests = _two_worker_pool()
    gens = _gens(db)
    g = gens.get("w2")
    ly = prov.record(canonical_path=young, scan_id="s", worker_id="w2", submitted_generation=g)
    lo = prov.record(canonical_path=old, scan_id="s", worker_id="w2", submitted_generation=g)
    _age(db, ly, 119)
    _age(db, lo, 120)

    w = _watcher(prov, pool, generations=gens)
    await w._pass_pending()

    assert _row(db, ly) == (None, None)
    assert _row(db, lo)[0] is not None
    assert _row(db, lo)[1] == "no_output"
    await pool.aclose()
    gens.close()


# ── 9-10: disabled owner + per-entry isolation ──────────────────────


@pytest.mark.asyncio
async def test_9_disabled_or_removed_owner_only_closes_on_sidecar(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    disabled_no_srt = "TV/W/disabled_no.mkv"
    disabled_srt = "TV/W/disabled_srt.mkv"
    removed = "TV/W/removed.mkv"
    _plant(disabled_no_srt, srt=False)
    _plant(disabled_srt, srt=True)
    _plant(removed, srt=False)
    l1 = prov.record(canonical_path=disabled_no_srt, scan_id="s", worker_id="w3")
    l2 = prov.record(canonical_path=disabled_srt, scan_id="s", worker_id="w3")
    l3 = prov.record(canonical_path=removed, scan_id="s", worker_id="gone")
    _age(db, l1, 600)
    _age(db, l3, 600)

    pool, requests = _two_worker_pool(
        extra=[("w3", _state(queued=["/media/TV/W/disabled_srt.mkv"]), {"state": "disabled"})]
    )
    assert "w3" not in {wr.id for wr in pool.enabled()}

    w = _watcher(prov, pool)
    await w._pass_pending()

    assert _row(db, l1) == (None, None)  # no sidecar -> never no_output
    assert _row(db, l2)[0] is not None and _row(db, l2)[1] == "written"
    assert _row(db, l3) == (None, None)  # id no longer in pool
    assert not [r for r in requests.get("w3", []) if r.url.path == "/queue"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_10_one_entry_exception_does_not_stop_the_next(subarr_env, tmp_path, caplog):
    prov, db = _ledger(tmp_path)
    bad = "TV/W/bad.mkv"
    good = "TV/W/good.mkv"
    _plant(bad, srt=False)
    _plant(good, srt=True)
    lb = prov.record(canonical_path=bad, scan_id="s", worker_id="w2")
    lg = prov.record(canonical_path=good, scan_id="s", worker_id="w2")

    pool, _requests = _two_worker_pool()
    w = _watcher(prov, pool)
    orig = w._find_srt_sidecar

    def flaky(canonical, since=None):
        if canonical == bad:
            raise RuntimeError("boom")
        return orig(canonical, since)

    w._find_srt_sidecar = flaky
    with caplog.at_level(logging.WARNING):
        await w._pass_pending()

    assert _row(db, lb) == (None, None)
    assert _row(db, lg)[0] is not None
    assert _row(db, lg)[1] == "written"
    assert any("boom" in r.message for r in caplog.records)
    await pool.aclose()


# ── 11-13: duplicates, single-worker identity, sidecar requirement ──


@pytest.mark.asyncio
async def test_11_queued_duplicates_queued_only_pool_order_and_non_pool(subarr_env):
    pool, _requests = _two_worker_pool(w2_overrides={"": "/w2media"})
    w = _watcher(None, pool)
    canonical = "TV/W/dup.mkv"

    # Both workers list their own mapped path -> pool worker order.
    w._last_queues = {
        "primary": _q(queued=["/media/TV/W/dup.mkv"]),
        "w2": _q(queued=["/w2media/TV/W/dup.mkv"]),
    }
    assert w.queued_duplicates(canonical) == [
        ("primary", "/media/TV/W/dup.mkv"),
        ("w2", "/w2media/TV/W/dup.mkv"),
    ]

    # Processing is not "queued": contributes nothing.
    w._last_queues = {"w2": _q(processing=["/w2media/TV/W/dup.mkv"])}
    assert w.queued_duplicates(canonical) == []

    # Only the w2 entry when only w2 queues it.
    w._last_queues = {"w2": _q(queued=["/w2media/TV/W/dup.mkv"])}
    assert w.queued_duplicates(canonical) == [("w2", "/w2media/TV/W/dup.mkv")]

    # A non-pool-aware subgen contributes nothing.
    class _FakeOnlyQueue:
        async def queue(self):
            return {"queued": [], "processing": []}

    w_single = _watcher(None, _FakeOnlyQueue())
    w_single._last_queues = {"w2": _q(queued=["/w2media/TV/W/dup.mkv"])}
    assert w_single.queued_duplicates(canonical) == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_12_single_worker_paths_are_unchanged(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    rel1 = "TV/W/single.mkv"
    _plant(rel1, srt=True)
    l1 = prov.record(canonical_path=rel1, scan_id="s")

    class _FakeSubgen:
        def __init__(self):
            self.calls: list[tuple] = []

        async def queue(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return {"queued": [], "processing": []}

    fake = _FakeSubgen()
    w = _watcher(prov, fake)
    await w._pass_pending()
    # queue() called with no arguments, exactly as today.
    assert fake.calls == [((), {})]
    assert _row(db, l1)[1] == "written"

    # A ONE-worker pool is not multi(): queue_all is never called.
    rel2 = "TV/W/oneworker.mkv"
    _plant(rel2, srt=True)
    l2 = prov.record(canonical_path=rel2, scan_id="s")
    pool, requests = make_pool({"primary": (_worker("primary"), _handler(_state()))})
    calls: list[int] = []

    async def boom(*args, **kwargs):
        calls.append(1)
        raise AssertionError("queue_all must not be called with one worker")

    pool.queue_all = boom
    w2 = _watcher(prov, pool)
    await w2._pass_pending()
    assert calls == []
    assert _row(db, l2)[0] is not None
    assert _row(db, l2)[1] == "written"
    assert any(r.url.path == "/queue" for r in requests["primary"])
    await pool.aclose()


@pytest.mark.asyncio
async def test_13_complete_by_canonical_sidecar_requirement(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    no_srt_default = "TV/W/cb_default.mkv"
    no_srt_required = "TV/W/cb_required_no.mkv"
    with_srt = "TV/W/cb_required_yes.mkv"
    _plant(no_srt_default, srt=False)
    _plant(no_srt_required, srt=False)
    _plant(with_srt, srt=True)
    la = prov.record(canonical_path=no_srt_default, scan_id="s")
    lb = prov.record(canonical_path=no_srt_required, scan_id="s")
    lc = prov.record(canonical_path=with_srt, scan_id="s")

    w = _watcher(prov, None)
    # Default arguments: completes without a sidecar, outcome untouched.
    assert await w.complete_by_canonical(no_srt_default) == 1
    assert _row(db, la)[0] is not None
    assert _row(db, la)[1] is None

    # require_sidecar=True with no sidecar: 0, still open.
    assert await w.complete_by_canonical(no_srt_required, require_sidecar=True) == 0
    assert _row(db, lb) == (None, None)

    # require_sidecar=True with a sidecar: 1, outcome written.
    assert await w.complete_by_canonical(with_srt, require_sidecar=True) == 1
    assert _row(db, lc)[0] is not None
    assert _row(db, lc)[1] == "written"


# ── review pins (diffmut survivors of the builder run) ──────────────


async def _pass_two(
    tmp_path, *, first, second_owner=None, w2_state=None, gens_bump=False, caps_no_queue=False
):
    """Record `first` (a kwargs dict for prov.record plus optional `age`,
    `srt`) BEFORE a plain second entry that has a sidecar and is listed
    nowhere; run one multi pass; return (db, first_id, second_id)."""
    import dataclasses

    prov, db = _ledger(tmp_path)
    _plant(first["canonical_path"], srt=first.pop("srt", False))
    age = first.pop("age", None)
    lf = prov.record(scan_id="s", **first)
    if age is not None:
        _age(db, lf, age)
    second = "TV/P/second.mkv"
    _plant(second, srt=True)
    ls = prov.record(canonical_path=second, scan_id="s", worker_id=second_owner)

    pool, _requests = _two_worker_pool(w2_state=w2_state)
    if caps_no_queue:
        pool.health.record_probe("w2", dataclasses.replace(pool.caps("w2"), has_queue=False))
    gens = _gens(db)
    if gens_bump:
        gens.bump("w2")
    w = _watcher(prov, pool, generations=gens)
    await w._pass_pending()
    await pool.aclose()
    return db, lf, ls


@pytest.mark.asyncio
async def test_pin_compat_skipped_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={"canonical_path": "TV/P/compat.mkv", "worker_id": "w2", "age": 600},
        caps_no_queue=True,
    )
    assert _row(db, lf) == (None, None)
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_listed_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={"canonical_path": "TV/P/listed.mkv", "worker_id": "w2", "srt": True},
        w2_state=_state(queued=["/media/TV/P/listed.mkv"]),
    )
    assert _row(db, lf) == (None, None)
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_arbitrated_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={
            "canonical_path": "TV/P/arb.mkv",
            "worker_id": "w2",
            "submitted_generation": 0,
            "age": 600,
        },
        gens_bump=True,
    )
    assert _row(db, lf) == (None, None)
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_waiting_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={"canonical_path": "TV/P/young.mkv", "worker_id": "w2", "age": 10},
    )
    assert _row(db, lf) == (None, None)
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_processing_items_count_and_junk_items_are_ignored(subarr_env, tmp_path):
    prov, db = _ledger(tmp_path)
    c = "TV/P/proc.mkv"
    _plant(c, srt=True)
    lc = prov.record(canonical_path=c, scan_id="s", worker_id="w2")
    w2_state = {
        "queue": {
            "queued": ["junk", {"nopath": 1}],
            "processing": [{"path": "/media/" + c}],
        },
        "fail": False,
    }
    pool, _requests = _two_worker_pool(w2_state=w2_state)
    w = _watcher(prov, pool)
    await w._pass_pending()
    assert _row(db, lc) == (None, None)
    await pool.aclose()


@pytest.mark.asyncio
async def test_pin_queued_duplicates_skips_missing_queue_and_wrong_paths(subarr_env):
    pool, _requests = _two_worker_pool(w2_overrides={"": "/d"})
    from subarr.completion_watcher import CompletionWatcher

    w = CompletionWatcher(subgen=pool, provenance=None)
    w._last_queues = {"w2": {"queued": [{"path": "/d/TV/x.mkv"}]}}
    assert w.queued_duplicates("TV/x.mkv") == [("w2", "/d/TV/x.mkv")]
    w._last_queues = {"w2": {"queued": [{"path": "/d/TV/other.mkv"}]}}
    assert w.queued_duplicates("TV/x.mkv") == []
    await pool.aclose()


def test_pin_app_wires_watcher_generations_and_worker_caps(app_with_stub):
    st = app_with_stub.app.state
    assert st.watcher._generations is st.subgen_generations
    assert st.watcher._worker_caps_provider("primary") is st.subgen.caps("primary")


@pytest.mark.asyncio
async def test_pin_no_output_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={"canonical_path": "TV/P/nosub.mkv", "worker_id": "w2", "age": 600},
    )
    assert _row(db, lf)[1] == "no_output"
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_unreadable_owner_entry_does_not_stop_the_pass(subarr_env, tmp_path):
    db, lf, ls = await _pass_two(
        tmp_path,
        first={"canonical_path": "TV/P/unread.mkv", "worker_id": "w2", "srt": True},
        w2_state=_state(fail=True),
    )
    assert _row(db, lf) == (None, None)
    assert _row(db, ls)[1] == "written"


@pytest.mark.asyncio
async def test_pin_queued_duplicates_continues_past_an_unmappable_worker(subarr_env):
    from subarr.completion_watcher import CompletionWatcher

    pool, _requests = make_pool(
        {
            "primary": (_worker("primary", path_overrides={"": None}), ok_handler()),
            "w2": (_worker("w2", path_overrides={"": "/d"}), ok_handler()),
        }
    )
    w = CompletionWatcher(subgen=pool, provenance=None)
    w._last_queues = {
        "primary": {"queued": [{"path": "/media/TV/x.mkv"}]},
        "w2": {"queued": [{"path": "/d/TV/x.mkv"}]},
    }
    assert w.queued_duplicates("TV/x.mkv") == [("w2", "/d/TV/x.mkv")]
    await pool.aclose()
