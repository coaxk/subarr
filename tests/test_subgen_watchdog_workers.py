"""Per-worker watchdog probing, generations and monotonic grace (#674, #679).

Edge cases pinned by this file:
  1. gone fires exactly at the grace boundary, not one probe later
  2. gone does not fire before the grace boundary
  3. gone requires >= 2 consecutive failed probes even after the grace elapsed
  4. gone re-arms after the worker recovers
  5. gone uses the monotonic clock, not the wall clock
  6. an identity change bumps ONLY that worker's generation and calls the hook
  7. a >= 2-failure bounce counts as a restart; a single blip does not
  8. a non-primary restart does not touch the primary's generation or legacy hook
  9. a primary restart calls BOTH the per-worker hook and the legacy hook
 10. a hung worker does not delay another worker's probe/hook
 11. one worker's hook or probe exception is logged and does not stop the others
 12. outage() is None while any enabled worker is reachable
 13. outage() appears only when every enabled worker has >= 2 failures, with
     earliest `since`, minimum `consecutive`, latest-streak `cause`
 14. a disabled worker is never probed and does not decide outage()
 15. probe_worker_now() probes immediately, makes an unprobed worker eligible,
     and raises KeyError for an unknown id
 16. a one-worker pool matches legacy outage()/set_caps semantics step by step
 17. a one-worker pool keeps get_caps() as baseline and never calls set_caps on
     an unreachable probe
 18. a multi-worker pool calls set_caps(combined_caps()) exactly once per cycle
     when any worker was reachable, never when all are unreachable
 19. a plain legacy object with only probe_capabilities() still works, including
     on_worker_restart("primary", ...)
 20. grace_from_env reads SUBGEN_HANDOFF_GRACE_S (default, valid, invalid)
 21. app.py passes the env grace and the app health book to the watchdog
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import socket

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr.subgen_watchdog import SubgenWatchdog, grace_from_env
from subarr.subgen_workers import PRIMARY_ID, Worker


class FakeClock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _caps(*, reachable: bool = True, version: str = "v", **kw):
    from subarr import subgen_client

    cls = subgen_client.SubgenCapabilities
    if not reachable:
        return cls.unreachable(kw.get("probe_failure"))
    return dataclasses.replace(
        cls.unreachable(),
        reachable=True,
        has_queue=True,
        has_batch=True,
        is_subarr_subgen=True,
        version=version,
        **kw,
    )


def _worker_flag(*, version: str = "v", up: bool = True, status: int = 500) -> dict:
    return {"version": version, "up": up, "status": status}


def _handler_for(flag: dict):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/status" and not flag["up"]:
            return httpx.Response(flag.get("status", 500), text="down")
        return ok_handler(
            version=f"Subgen {flag['version']}",
            queue={"queued": [], "processing": []},
        )(req)

    return handler


def _make_two(*, eligible=True, generations=None, health=None, w2_state="active"):
    flags = {PRIMARY_ID: _worker_flag(), "w2": _worker_flag()}
    workers = {
        PRIMARY_ID: Worker(PRIMARY_ID, "subgen", "http://primary:9000"),
        "w2": Worker("w2", "w2", "http://w2:9000", state=w2_state),
    }
    specs = {wid: (workers[wid], _handler_for(flags[wid])) for wid in flags}
    pool, requests = make_pool(specs, eligible=eligible, generations=generations, health=health)
    return pool, requests, flags


def _watchdog(
    pool,
    *,
    clock: FakeClock | None = None,
    initial_caps=None,
    generations=None,
    book=None,
    on_worker_restart=None,
    on_worker_gone=None,
    on_restart=None,
    grace_s: float = 300.0,
):
    box = {"caps": initial_caps, "sets": []}

    def set_caps(c):
        box["sets"].append(c)
        box["caps"] = c

    wd = SubgenWatchdog(
        subgen_provider=lambda: pool,
        get_caps=lambda: box["caps"],
        set_caps=set_caps,
        on_restart=on_restart,
        on_worker_restart=on_worker_restart,
        on_worker_gone=on_worker_gone,
        grace_s=grace_s,
        clock=clock if clock is not None else FakeClock(0.0),
        generations=generations,
        book=book,
    )
    return wd, box


@pytest.mark.asyncio
async def test_gone_fires_at_exactly_grace():
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False

    await wd._probe_once()  # first failure at 0.0
    assert gone == []
    clock.t = 300.0
    await wd._probe_once()  # second failure at exactly grace
    assert gone == ["w2"]
    clock.t = 400.0
    await wd._probe_once()  # third failure, already fired for this streak
    assert gone == ["w2"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_gone_not_before_grace():
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()
    clock.t = 299.999
    await wd._probe_once()
    assert gone == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_gone_needs_two_failed_probes_even_after_grace():
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()  # one failed probe at 0.0

    flags["w2"]["up"] = True
    clock.t = 1000.0
    await wd._probe_once()  # recovery re-arms the streak

    flags["w2"]["up"] = False
    clock.t = 1001.0
    await wd._probe_once()  # consecutive == 1
    assert gone == []

    clock.t = 1301.0
    await wd._probe_once()  # consecutive == 2, 300s since 1001.0
    assert gone == ["w2"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_gone_rearms_after_recovery():
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()
    clock.t = 300.0
    await wd._probe_once()
    assert gone == ["w2"]

    flags["w2"]["up"] = True
    clock.t = 301.0
    await wd._probe_once()  # reachable clears the fired flag

    flags["w2"]["up"] = False
    clock.t = 302.0
    await wd._probe_once()  # first failure of the new streak
    clock.t = 602.0
    await wd._probe_once()  # second failure >= grace later
    assert gone == ["w2", "w2"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_gone_uses_monotonic_not_wall(monkeypatch):
    import subarr.subgen_watchdog as wd_mod

    wall = {"t": 1000.0}
    monkeypatch.setattr(wd_mod.time, "time", lambda: wall["t"])
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()
    wall["t"] += 86400.0  # wall clock jumps a day
    clock.t = 10.0  # monotonic clock only advances 10s
    await wd._probe_once()
    assert gone == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_restart_by_identity_bumps_generation_and_calls_hook(tmp_path):
    from subarr.migrate import run_migrations
    from subarr.subgen_generations import GenerationStore

    db = tmp_path / "g.db"
    run_migrations(db)
    store = GenerationStore(db)
    pool, _requests, flags = _make_two(generations=store)
    calls = []

    async def on_restart(wid, old, new, at):
        calls.append((wid, old, new, at))

    wd, _box = _watchdog(pool, generations=store, on_worker_restart=on_restart)
    await wd._probe_once()  # seeded "v" vs probed "v": no restart
    assert calls == []
    assert store.get("w2") == 0

    flags["w2"]["version"] = "2026.12.5"
    await wd._probe_once()
    assert store.get("w2") == 1
    assert len(calls) == 1
    wid, old, new, at = calls[0]
    assert wid == "w2"
    assert old.version == "v"
    assert new.version == "2026.12.5"
    assert isinstance(at, float)
    store.close()
    await pool.aclose()


@pytest.mark.asyncio
async def test_bounce_after_two_failures_counts_as_restart():
    calls = []

    async def on_restart(wid, old, new, at):
        calls.append(wid)

    # Two failures then success with the SAME identity -> bounce restart.
    pool, _requests, flags = _make_two()
    wd, _box = _watchdog(pool, on_worker_restart=on_restart)
    flags["w2"]["up"] = False
    await wd._probe_once()
    await wd._probe_once()
    assert calls == []
    flags["w2"]["up"] = True
    await wd._probe_once()
    assert calls == ["w2"]
    await pool.aclose()

    # One failure then success -> transient blip, no restart.
    calls2 = []

    async def on_restart2(wid, old, new, at):
        calls2.append(wid)

    pool2, _requests2, flags2 = _make_two()
    wd2, _box2 = _watchdog(pool2, on_worker_restart=on_restart2)
    flags2["w2"]["up"] = False
    await wd2._probe_once()
    flags2["w2"]["up"] = True
    await wd2._probe_once()
    assert calls2 == []
    await pool2.aclose()


@pytest.mark.asyncio
async def test_one_worker_restart_does_not_touch_other(tmp_path):
    from subarr.migrate import run_migrations
    from subarr.subgen_generations import GenerationStore

    db = tmp_path / "g.db"
    run_migrations(db)
    store = GenerationStore(db)
    pool, _requests, flags = _make_two(generations=store)
    worker_calls = []
    legacy_calls = []

    async def on_worker_restart(wid, old, new, at):
        worker_calls.append(wid)

    async def on_restart(old, new, at):
        legacy_calls.append((old, new, at))

    wd, _box = _watchdog(pool, generations=store, on_worker_restart=on_worker_restart, on_restart=on_restart)
    await wd._probe_once()

    flags["w2"]["version"] = "2026.12.5"
    await wd._probe_once()
    assert store.get("w2") == 1
    assert store.get("primary") == 0
    assert worker_calls == ["w2"]
    assert legacy_calls == []
    assert wd.last_restart_at is None
    store.close()
    await pool.aclose()


@pytest.mark.asyncio
async def test_primary_restart_calls_legacy_hook_too():
    pool, _requests, flags = _make_two()
    worker_calls = []
    legacy_calls = []

    async def on_worker_restart(wid, old, new, at):
        worker_calls.append((wid, old, new, at))

    async def on_restart(old, new, at):
        legacy_calls.append((old, new, at))

    wd, _box = _watchdog(pool, on_worker_restart=on_worker_restart, on_restart=on_restart)
    await wd._probe_once()
    assert worker_calls == [] and legacy_calls == []

    flags["primary"]["version"] = "2026.12.5"
    await wd._probe_once()
    assert len(worker_calls) == 1
    assert len(legacy_calls) == 1
    wid, old, new, at = worker_calls[0]
    assert wid == "primary"
    assert old.version == "v" and new.version == "2026.12.5"
    old_l, new_l, at_l = legacy_calls[0]
    assert old_l.version == "v" and new_l.version == "2026.12.5"
    assert at == at_l == wd.last_restart_at
    assert wd.last_restart_from == {"patch_rev": None, "version": "v"}
    assert wd.last_restart_to == {"patch_rev": None, "version": "2026.12.5"}
    await pool.aclose()


@pytest.mark.asyncio
async def test_hung_worker_does_not_delay_other():
    pool, _requests, flags = _make_two()
    flags["primary"]["version"] = "2026.12.5"
    restarts = []

    async def on_restart(wid, old, new, at):
        restarts.append(wid)

    wd, _box = _watchdog(pool, on_worker_restart=on_restart)
    gate = asyncio.Event()
    real_probe = pool.probe_worker

    async def hanging(worker_id):
        if worker_id == "w2":
            await gate.wait()
        return await real_probe(worker_id)

    pool.probe_worker = hanging
    task = asyncio.create_task(wd._probe_once())
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1.0
        while "primary" not in restarts and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert restarts == ["primary"]
        assert not task.done(), "the cycle must still be waiting on the hung w2 probe"
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await pool.aclose()


@pytest.mark.asyncio
async def test_exception_in_one_worker_does_not_stop_other(caplog):
    # (a) on_worker_restart raising for w2 is logged; primary still evaluated.
    pool, _requests, flags = _make_two()
    flags["primary"]["version"] = "2026.12.5"
    flags["w2"]["version"] = "2026.12.5"
    seen = []

    async def on_restart(wid, old, new, at):
        if wid == "w2":
            raise RuntimeError("w2 hook boom")
        seen.append(wid)

    wd, _box = _watchdog(pool, on_worker_restart=on_restart)
    with caplog.at_level(logging.WARNING, logger="subarr.subgen_watchdog"):
        await wd._probe_once()
    assert seen == ["primary"]
    assert any("w2 hook boom" in r.getMessage() for r in caplog.records)
    await pool.aclose()

    # (b) a probe that raises for w2 still lets primary's hook run and the
    # cycle re-raises afterwards.
    pool2, _requests2, flags2 = _make_two()
    flags2["primary"]["version"] = "2026.12.5"
    seen2 = []

    async def on_restart2(wid, old, new, at):
        seen2.append(wid)

    wd2, _box2 = _watchdog(pool2, on_worker_restart=on_restart2)
    real_probe = pool2.probe_worker

    async def flaky_probe(worker_id):
        if worker_id == "w2":
            raise RuntimeError("probe boom")
        return await real_probe(worker_id)

    pool2.probe_worker = flaky_probe
    caplog.clear()
    with (
        caplog.at_level(logging.WARNING, logger="subarr.subgen_watchdog"),
        pytest.raises(RuntimeError, match="probe boom"),
    ):
        await wd2._probe_once()
    assert seen2 == ["primary"]
    assert any("w2" in r.getMessage() and "probe boom" in r.getMessage() for r in caplog.records)
    await pool2.aclose()


@pytest.mark.asyncio
async def test_outage_none_while_any_worker_reachable():
    pool, _requests, flags = _make_two()
    flags["primary"]["up"] = False
    wd, _box = _watchdog(pool)
    for _ in range(5):
        await wd._probe_once()
        assert wd.outage() is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_outage_when_all_enabled_unreachable(monkeypatch):
    import subarr.subgen_watchdog as wd_mod

    pool, _requests, flags = _make_two()
    flags["primary"]["up"] = False
    flags["primary"]["status"] = 500
    w2_fail_status = 503
    times = [100.0, 200.0, 300.0, 400.0]
    now = {"t": times[0]}
    monkeypatch.setattr(wd_mod.time, "time", lambda: now["t"])
    wd, _box = _watchdog(pool)

    for i, t in enumerate(times):
        now["t"] = t
        if i == 2:  # w2 goes down from cycle 3 on
            flags["w2"]["up"] = False
            flags["w2"]["status"] = w2_fail_status
        await wd._probe_once()
        if i == 2:
            assert wd.outage() is None, "w2 has only 1 failure after 3 cycles"

    o = wd.outage()
    assert o is not None
    assert o["since"] == 100.0
    assert o["consecutive"] == 2
    assert o["cause"] == "http_503"
    assert o["seconds"] == 300.0
    await pool.aclose()


@pytest.mark.asyncio
async def test_disabled_worker_not_probed():
    pool, requests, flags = _make_two(w2_state="disabled")
    flags["primary"]["up"] = False
    flags["primary"]["status"] = 500
    wd, _box = _watchdog(pool)
    await wd._probe_once()
    await wd._probe_once()
    assert requests["w2"] == []
    o = wd.outage()
    assert o is not None
    assert o["consecutive"] == 2
    assert o["cause"] == "http_500"
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_now_probes_immediately():
    from subarr.subgen_health import WorkerHealthBook

    book = WorkerHealthBook()
    pool, requests, _flags = _make_two(eligible=False, health=book)
    wd, _box = _watchdog(pool, book=book)
    assert book.is_eligible("w2") is False

    await wd.probe_worker_now("w2")
    assert book.is_eligible("w2") is True
    status_reqs = [r for r in requests["w2"] if r.method == "GET" and r.url.path == "/status"]
    assert len(status_reqs) == 1
    assert requests["primary"] == []

    with pytest.raises(KeyError):
        await wd.probe_worker_now("nope")
    await pool.aclose()


def test_one_worker_pool_matches_legacy_outage_semantics(monkeypatch):
    import subarr.subgen_watchdog as wd_mod
    from subarr import subgen_client

    wall = {"t": 0.0}
    monkeypatch.setattr(wd_mod.time, "time", lambda: wall["t"])

    class _LegacyScript:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.i = 0

        async def probe_capabilities(self):
            from subarr import subgen_client as sc

            outcome = self.outcomes[min(self.i, len(self.outcomes) - 1)]
            self.i += 1
            if outcome[0] == "down":
                return sc.SubgenCapabilities.unreachable(outcome[1])
            return dataclasses.replace(
                sc.SubgenCapabilities.unreachable(),
                reachable=True,
                has_queue=True,
                has_batch=True,
                is_subarr_subgen=True,
                version=outcome[1],
            )

    class _PoolScriptHandler:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.i = 0

        def __call__(self, req: httpx.Request) -> httpx.Response:
            if req.method == "GET" and req.url.path == "/status":
                outcome = self.outcomes[min(self.i, len(self.outcomes) - 1)]
                self.i += 1
                if outcome[0] == "down":
                    cause = outcome[1]
                    if cause == "refused":
                        raise httpx.ConnectError("refused", request=req) from ConnectionRefusedError()
                    if cause == "dns":
                        raise httpx.ConnectError("dns", request=req) from socket.gaierror()
                    raise AssertionError(f"unknown cause {cause}")
                return httpx.Response(200, json={"version": f"Subgen {outcome[1]}"})
            if req.method == "GET" and req.url.path == "/queue":
                return httpx.Response(200, json={"queued": [], "processing": []})
            return httpx.Response(404)

    scenarios = [
        ("blip", True, [("down", "refused")]),
        (
            "two_failures_with_since_and_cause",
            True,
            [("down", "dns"), ("down", "refused"), ("down", "refused")],
        ),
        (
            "recovery",
            True,
            [("down", "refused"), ("down", "refused"), ("ok", "2026.08.1")],
        ),
        ("never_reachable_boot", False, [("down", "dns"), ("down", "dns")]),
    ]

    async def run_legacy_async(initial, outcomes, walls):
        box = {"caps": initial, "sets": []}

        def set_caps(c):
            box["sets"].append(dataclasses.asdict(c))
            box["caps"] = c

        wd = SubgenWatchdog(
            subgen=_LegacyScript(outcomes),
            get_caps=lambda: box["caps"],
            set_caps=set_caps,
        )
        outages = []
        for i in range(len(outcomes)):
            wall["t"] = walls[i]
            await wd._probe_once()
            outages.append(wd.outage())
        return outages, box["sets"]

    async def run_pool_async(initial, outcomes, walls):
        box = {"caps": initial, "sets": []}

        def set_caps(c):
            box["sets"].append(dataclasses.asdict(c))
            box["caps"] = c

        primary = Worker(PRIMARY_ID, "subgen", "http://primary:9000")
        pool, _requests = make_pool({"primary": (primary, _PoolScriptHandler(outcomes))}, eligible=False)
        wd = SubgenWatchdog(
            subgen_provider=lambda: pool,
            get_caps=lambda: box["caps"],
            set_caps=set_caps,
        )
        outages = []
        try:
            for i in range(len(outcomes)):
                wall["t"] = walls[i]
                await wd._probe_once()
                outages.append(wd.outage())
        finally:
            await pool.aclose()
        return outages, box["sets"]

    async def go():
        for name, initially_up, outcomes in scenarios:
            walls = [1000.0 + 30.0 * i for i in range(len(outcomes))]
            if initially_up:
                initial = dataclasses.replace(
                    subgen_client.SubgenCapabilities.unreachable(),
                    reachable=True,
                    has_queue=True,
                    has_batch=True,
                    is_subarr_subgen=True,
                    version="2026.08.1",
                )
            else:
                initial = subgen_client.SubgenCapabilities.unreachable("dns")

            legacy_outages, legacy_sets = await run_legacy_async(initial, outcomes, walls)
            pool_outages, pool_sets = await run_pool_async(initial, outcomes, walls)

            assert pool_outages == legacy_outages, name
            assert pool_sets == legacy_sets, name

            if name == "blip":
                assert legacy_outages == [None]
                assert legacy_sets == []
            elif name == "two_failures_with_since_and_cause":
                assert legacy_outages[0] is None
                assert legacy_outages[1] == {
                    "since": 1000.0,
                    "seconds": 30.0,
                    "consecutive": 2,
                    "cause": "refused",
                }
                assert legacy_outages[2] == {
                    "since": 1000.0,
                    "seconds": 60.0,
                    "consecutive": 3,
                    "cause": "refused",
                }
                assert pool_sets == []
            elif name == "recovery":
                assert legacy_outages[-1] is None
                assert len(legacy_sets) == 1
                assert len(pool_sets) == 1 and pool_sets[0]["reachable"] is True
            elif name == "never_reachable_boot":
                assert legacy_outages[-1] is not None
                assert legacy_outages[-1]["cause"] == "dns"
                assert pool_sets == []

    asyncio.run(go())


@pytest.mark.asyncio
async def test_single_worker_pool_unreachable_never_calls_set_caps_and_keeps_get_caps_baseline():
    primary = Worker(PRIMARY_ID, "subgen", "http://primary:9000")
    flag = _worker_flag(version="v")
    pool, _requests = make_pool({"primary": (primary, _handler_for(flag))}, eligible=False)
    # Book has DIFFERENT reachable caps than get_caps(): baseline must be get_caps().
    pool.health.seed_caps("primary", _caps(reachable=True, version="v0"))
    restarts = []

    async def on_restart(wid, old, new, at):
        restarts.append((wid, old, new, at))

    box = {"caps": _caps(reachable=True, version="v"), "sets": []}

    def set_caps(c):
        box["sets"].append(c)
        box["caps"] = c

    wd = SubgenWatchdog(
        subgen_provider=lambda: pool,
        get_caps=lambda: box["caps"],
        set_caps=set_caps,
        on_worker_restart=on_restart,
        clock=FakeClock(0.0),
    )
    await wd._probe_once()
    assert restarts == []
    assert len(box["sets"]) == 1
    assert box["sets"][0].version == "v"

    flag["up"] = False
    await wd._probe_once()
    assert len(box["sets"]) == 1, "an unreachable probe must never call set_caps"
    await pool.aclose()


@pytest.mark.asyncio
async def test_multi_set_caps_combined_once_per_cycle():
    pool, _requests, flags = _make_two()
    box = {"caps": None, "sets": []}

    def set_caps(c):
        box["sets"].append(c)
        box["caps"] = c

    wd = SubgenWatchdog(
        subgen_provider=lambda: pool,
        get_caps=lambda: box["caps"],
        set_caps=set_caps,
        clock=FakeClock(0.0),
    )
    await wd._probe_once()
    assert len(box["sets"]) == 1
    assert dataclasses.asdict(box["sets"][0]) == dataclasses.asdict(pool.combined_caps())

    await wd._probe_once()
    assert len(box["sets"]) == 2
    assert dataclasses.asdict(box["sets"][1]) == dataclasses.asdict(pool.combined_caps())

    flags["primary"]["up"] = False
    flags["w2"]["up"] = False
    await wd._probe_once()
    assert len(box["sets"]) == 2, "no reachable worker -> no set_caps"
    await pool.aclose()


@pytest.mark.asyncio
async def test_legacy_fake_subgen_still_works():
    from subarr import subgen_client

    class PlainSubgen:
        """Only probe_capabilities(); no pool methods, no MagicMock."""

        def __init__(self, script):
            self.script = list(script)
            self.i = 0

        async def probe_capabilities(self):
            item = self.script[min(self.i, len(self.script) - 1)]
            self.i += 1
            return item

    def reachable(version):
        return dataclasses.replace(
            subgen_client.SubgenCapabilities.unreachable(),
            reachable=True,
            has_queue=True,
            has_batch=True,
            is_subarr_subgen=True,
            version=version,
        )

    script = [
        subgen_client.SubgenCapabilities.unreachable("refused"),
        subgen_client.SubgenCapabilities.unreachable("refused"),
        reachable("v2"),
    ]
    box = {"caps": reachable("v1"), "sets": []}

    def set_caps(c):
        box["sets"].append(c)
        box["caps"] = c

    legacy_calls = []
    worker_calls = []

    async def on_restart(old, new, at):
        legacy_calls.append((old, new, at))

    async def on_worker_restart(wid, old, new, at):
        worker_calls.append((wid, old, new, at))

    wd = SubgenWatchdog(
        subgen=PlainSubgen(script),
        get_caps=lambda: box["caps"],
        set_caps=set_caps,
        on_restart=on_restart,
        on_worker_restart=on_worker_restart,
        clock=FakeClock(0.0),
    )
    await wd._probe_once()
    assert wd.outage() is None
    await wd._probe_once()
    o = wd.outage()
    assert o is not None
    assert o["cause"] == "refused"
    assert o["consecutive"] == 2
    assert box["sets"] == []

    await wd._probe_once()
    assert wd.outage() is None
    assert len(legacy_calls) == 1
    assert len(worker_calls) == 1
    wid, old, new, at = worker_calls[0]
    assert wid == "primary"
    assert old.version == "v1" and new.version == "v2"
    old_l, new_l, at_l = legacy_calls[0]
    assert old is old_l and new is new_l
    assert at == at_l == wd.last_restart_at
    assert len(box["sets"]) == 1
    assert box["sets"][0].version == "v2"


def test_grace_from_env(caplog, monkeypatch):
    assert grace_from_env({}) == 300.0
    assert grace_from_env({"SUBGEN_HANDOFF_GRACE_S": "120"}) == 120.0

    for raw in ("abc", "0", "-5"):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="subarr.subgen_watchdog"):
            assert grace_from_env({"SUBGEN_HANDOFF_GRACE_S": raw}) == 300.0
        assert any(
            r.levelno == logging.WARNING and "SUBGEN_HANDOFF_GRACE_S" in r.getMessage()
            for r in caplog.records
        ), raw

    monkeypatch.delenv("SUBGEN_HANDOFF_GRACE_S", raising=False)
    assert grace_from_env() == 300.0
    monkeypatch.setenv("SUBGEN_HANDOFF_GRACE_S", "120")
    assert grace_from_env() == 120.0


@pytest.fixture
def subgen_grace_42(monkeypatch):
    monkeypatch.setenv("SUBGEN_HANDOFF_GRACE_S", "42")
    return 42.0


def test_app_passes_grace_and_book(subgen_grace_42, app_with_stub):
    state = app_with_stub.app.state
    wd = state.subgen_watchdog
    assert wd.grace_s == 42.0
    assert wd.worker_state("primary") is state.worker_health.get("primary")


# --- Review additions: pin branches the builder's tests left open (#674) ---


class _Seq:
    """Legacy single client: scripted probe results, the last one repeats."""

    def __init__(self, results):
        self.results = list(results)

    async def probe_capabilities(self):
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


def _store(tmp_path):
    from subarr.migrate import run_migrations
    from subarr.subgen_generations import GenerationStore

    db = tmp_path / "g.db"
    run_migrations(db)
    return GenerationStore(db)


@pytest.mark.asyncio
async def test_gone_grace_measured_from_streak_start_not_zero():
    pool, _requests, flags = _make_two()
    clock = FakeClock(1000.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()  # streak starts at 1000.0
    clock.t = 1299.0
    await wd._probe_once()
    assert gone == []
    clock.t = 1300.0
    await wd._probe_once()
    assert gone == ["w2"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_success_recorded_by_another_path_restarts_streak_and_rearms_gone():
    pool, _requests, flags = _make_two()
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd, _box = _watchdog(pool, clock=clock, on_worker_gone=on_gone)
    flags["w2"]["up"] = False
    await wd._probe_once()
    clock.t = 300.0
    await wd._probe_once()
    assert gone == ["w2"]

    # The pool's own probe path (boot probe, onboarding reprobe) sees w2 up.
    flags["w2"]["up"] = True
    await pool.probe_worker("w2")
    flags["w2"]["up"] = False

    clock.t = 1000.0
    await wd._probe_once()  # new streak at 1000.0
    clock.t = 1001.0
    await wd._probe_once()
    assert gone == ["w2"], "grace must restart with the new streak"
    clock.t = 1300.0
    await wd._probe_once()
    assert gone == ["w2", "w2"], "gone must re-arm after a success on another path"
    await pool.aclose()


@pytest.mark.asyncio
async def test_reenabled_worker_gets_fresh_grace():
    from subarr.subgen_health import WorkerHealthBook

    health = WorkerHealthBook()
    up_pool, _r, flags = _make_two(health=health)
    off_pool, _r2, off_flags = _make_two(health=health, w2_state="disabled", eligible=False)
    current = {"pool": up_pool}
    clock = FakeClock(0.0)
    gone = []

    async def on_gone(wid):
        gone.append(wid)

    wd = SubgenWatchdog(
        subgen_provider=lambda: current["pool"],
        get_caps=lambda: None,
        set_caps=lambda c: None,
        on_worker_gone=on_gone,
        clock=clock,
    )
    flags["w2"]["up"] = False
    await wd._probe_once()  # w2 streak starts at 0.0
    current["pool"] = off_pool  # w2 disabled
    clock.t = 500.0
    await wd._probe_once()
    current["pool"] = up_pool  # re-enabled, still down
    clock.t = 1000.0
    await wd._probe_once()  # book consecutive is already 2: must not fire at once
    assert gone == []
    clock.t = 1300.0
    await wd._probe_once()
    assert gone == ["w2"]
    await up_pool.aclose()
    await off_pool.aclose()


@pytest.mark.asyncio
async def test_pool_without_store_uses_constructor_generations(tmp_path):
    store = _store(tmp_path)
    pool, _requests, flags = _make_two(generations=None)
    wd, _box = _watchdog(pool, generations=store)
    flags["w2"]["version"] = "2026.12.5"
    await wd._probe_once()
    assert store.get("w2") == 1
    assert store.get(PRIMARY_ID) == 0
    store.close()
    await pool.aclose()


@pytest.mark.asyncio
async def test_multi_primary_without_book_caps_uses_get_caps_baseline():
    from subarr.subgen_health import WorkerHealthBook

    pool, _requests, flags = _make_two(eligible=False, health=WorkerHealthBook())
    calls = []

    async def on_restart(wid, old, new, at):
        calls.append(wid)

    wd, _box = _watchdog(pool, initial_caps=_caps(version="old"), on_worker_restart=on_restart)
    await wd._probe_once()  # primary: get_caps "old" vs probed "v" -> restart; w2: no baseline -> adopt
    assert calls == [PRIMARY_ID]
    await pool.aclose()


@pytest.mark.asyncio
async def test_legacy_unreachable_bumps_generation_and_worker_state(tmp_path):
    store = _store(tmp_path)
    legacy = _Seq([_caps(reachable=False, probe_failure="http_500"), _caps()])
    wd = SubgenWatchdog(
        subgen=legacy,
        get_caps=lambda: None,
        set_caps=lambda c: None,
        generations=store,
    )
    await wd._probe_once()
    assert store.get(PRIMARY_ID) == 1
    rt = wd.worker_state(PRIMARY_ID)
    assert rt is wd._book.get(PRIMARY_ID)
    assert rt.consecutive_unreachable == 1
    await wd._probe_once()  # reachable: no bump
    assert store.get(PRIMARY_ID) == 1
    assert wd.worker_state(PRIMARY_ID).consecutive_unreachable == 0
    store.close()


def test_type_with_only_probe_worker_is_not_a_pool():
    from subarr.subgen_watchdog import _is_pool

    class OnlyProbe:
        async def probe_worker(self, wid):
            return None

    class OnlyEnabled:
        def enabled(self):
            return []

    assert not _is_pool(OnlyProbe())
    assert not _is_pool(OnlyEnabled())


def test_grace_from_env_accepts_fractional_seconds():
    assert grace_from_env({"SUBGEN_HANDOFF_GRACE_S": "0.5"}) == 0.5


@pytest.mark.asyncio
async def test_outage_cause_defaults_to_transport_when_none():
    pool, _requests, flags = _make_two()
    wd, _box = _watchdog(pool)
    flags[PRIMARY_ID]["up"] = False
    flags["w2"]["up"] = False
    await wd._probe_once()
    await wd._probe_once()
    pool.health.get("w2").last_failure_cause = None
    pool.health.get(PRIMARY_ID).last_failure_cause = None
    assert wd.outage()["cause"] == "transport"
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_now_runs_restart_detection_and_sets_combined(tmp_path):
    store = _store(tmp_path)
    pool, _requests, flags = _make_two(generations=store)
    calls = []

    async def on_restart(wid, old, new, at):
        calls.append(wid)

    wd, box = _watchdog(pool, on_worker_restart=on_restart)
    flags["w2"]["version"] = "2026.12.5"
    new = await wd.probe_worker_now("w2")
    assert new.reachable and "2026.12.5" in new.version
    assert calls == ["w2"]
    assert store.get("w2") == 1
    assert len(box["sets"]) == 1
    assert dataclasses.asdict(box["sets"][0]) == dataclasses.asdict(pool.combined_caps())

    flags["w2"]["up"] = False
    await wd.probe_worker_now("w2")
    assert len(box["sets"]) == 1, "an unreachable probe must not set caps"
    store.close()
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_now_single_worker_sets_fresh_caps_not_combined():
    pool, _requests = make_pool(
        {PRIMARY_ID: (Worker(PRIMARY_ID, "subgen", "http://primary:9000"), ok_handler(version="Subgen 2"))}
    )
    wd, box = _watchdog(pool, initial_caps=_caps(version="Subgen 2"))
    new = await wd.probe_worker_now(PRIMARY_ID)
    assert box["sets"] == [new]
    await pool.aclose()


@pytest.mark.asyncio
async def test_probe_worker_now_legacy_target():
    legacy = _Seq([_caps(version="a")])
    box = {"caps": None}
    wd = SubgenWatchdog(subgen=legacy, get_caps=lambda: box["caps"], set_caps=lambda c: box.update(caps=c))
    with pytest.raises(KeyError):
        await wd.probe_worker_now("w2")
    new = await wd.probe_worker_now(PRIMARY_ID)
    assert new.version == "a"
    assert box["caps"] is new


@pytest.mark.asyncio
async def test_probe_worker_now_unknown_pool_worker_raises_before_probing():
    pool, requests, _flags = _make_two()
    wd, _box = _watchdog(pool)
    with pytest.raises(KeyError):
        await wd.probe_worker_now("nope")
    assert all(len(r) == 0 for r in requests.values())
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_worker_first_reach_after_unreachable_boot_adopts_without_restart():
    pool, _requests = make_pool(
        {PRIMARY_ID: (Worker(PRIMARY_ID, "subgen", "http://primary:9000"), ok_handler(version="Subgen 2"))},
        eligible=False,
    )
    restarts, worker_restarts = [], []

    async def on_restart(old, new, at):
        restarts.append(at)

    async def on_worker_restart(wid, old, new, at):
        worker_restarts.append(wid)

    boot = _caps(reachable=False, probe_failure="transport")
    wd, box = _watchdog(pool, initial_caps=boot, on_restart=on_restart, on_worker_restart=on_worker_restart)
    await wd._probe_once()
    assert len(box["sets"]) == 1 and box["sets"][0].reachable
    assert restarts == [] and worker_restarts == []
    assert wd.last_restart_at is None
    await pool.aclose()
