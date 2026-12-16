"""SubgenPool routing and pass-through (#674, #679)."""

from __future__ import annotations

import httpx
import pytest
from pool_helpers import make_pool, ok_handler

from subarr import subgen_client
from subarr.subgen_client import SubgenCapabilities, SubgenClient
from subarr.subgen_health import WorkerHealthBook
from subarr.subgen_workers import Worker


@pytest.mark.asyncio
async def test_status_two_workers_routes_to_lowest_level():
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    body = await pool.status()
    assert body == {"version": "Subgen 2026.12.4, stable-ts 0.7"}
    assert [r.url.path for r in requests["w_b"]] == ["/status"]
    assert requests["w_a"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_status_skips_ineligible_worker():
    health = WorkerHealthBook()
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())}, health=health)
    health.record_probe("w_b", SubgenCapabilities.unreachable())
    await pool.status()
    assert requests["w_b"] == []
    assert [r.url.path for r in requests["w_a"]] == ["/status"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_status_skips_paused_worker():
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1, state="paused")
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    await pool.status()
    assert requests["w_b"] == []
    assert [r.url.path for r in requests["w_a"]] == ["/status"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_status_skips_draining_worker():
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1, state="draining")
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    await pool.status()
    assert requests["w_b"] == []
    assert [r.url.path for r in requests["w_a"]] == ["/status"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_status_same_level_ties_by_list_order():
    w_a = Worker("w_a", "a", "http://a:9000", level=1)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    await pool.status()
    assert [r.url.path for r in requests["w_a"]] == ["/status"]
    assert requests["w_b"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_detect_language_robust_translates_path_for_selected_worker(two_libraries):
    from subarr import subgen_pool

    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1, path_overrides={"": "/d"})
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    result = await pool.detect_language_robust("/media/TV/a.mkv", chunks=4, chunk_length_s=12, track=1)
    assert result == {"language": "en"}
    assert requests["w_a"] == []
    assert len(requests["w_b"]) == 1
    req = requests["w_b"][0]
    assert req.url.path == "/detect_language_robust"
    assert dict(req.url.params) == {
        "path": "/d/TV/a.mkv",
        "chunks": "4",
        "chunk_length_s": "12",
        "track": "1",
    }
    await pool.aclose()


@pytest.mark.asyncio
async def test_detect_language_robust_primary_selected_path_unchanged(two_libraries):
    from subarr import subgen_pool

    w_p = Worker("primary", "p", "http://p:9000", level=1)
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    pool, requests = make_pool({"primary": (w_p, ok_handler()), "w_a": (w_a, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    await pool.detect_language_robust("/media/TV/a.mkv")
    assert requests["w_a"] == []
    assert dict(requests["primary"][0].url.params)["path"] == "/media/TV/a.mkv"
    await pool.aclose()


@pytest.mark.asyncio
async def test_detect_language_robust_skips_worker_not_mounting_library(two_libraries):
    from subarr import subgen_pool

    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1, path_overrides={"disk2": None})
    pool, requests = make_pool({"w_b": (w_b, ok_handler()), "w_a": (w_a, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    await pool.detect_language_robust("/media2/M/b.mkv")
    assert requests["w_b"] == []
    assert dict(requests["w_a"][0].url.params)["path"] == "/media2/M/b.mkv"
    await pool.aclose()


@pytest.mark.asyncio
async def test_asr_local_file_routes_without_library(tmp_path):
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"RIFF")
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    text = await pool.asr(local_file=str(clip))
    assert text == "1\n00:00:00,000 --> 00:00:01,000\nhi\n"
    assert requests["w_a"] == []
    assert len(requests["w_b"]) == 1
    req = requests["w_b"][0]
    assert req.url.path == "/asr"
    assert "path" not in req.url.params
    await pool.aclose()


@pytest.mark.asyncio
async def test_asr_path_not_in_any_library_passed_unchanged(two_libraries):
    from subarr import subgen_pool

    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1, path_overrides={"": "/d"})
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    await pool.asr(path="/elsewhere/x.wav")
    assert requests["w_a"] == []
    assert dict(requests["w_b"][0].url.params)["path"] == "/elsewhere/x.wav"
    await pool.aclose()


@pytest.mark.asyncio
async def test_asr_forwards_task_language_return_language_and_timeout(two_libraries):
    from subarr import subgen_pool

    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    result = await pool.asr(
        path="/media/TV/a.mkv",
        task="translate",
        language="fr",
        return_language=True,
        timeout_s=123.0,
    )
    assert requests["w_a"] == []
    req = requests["w_b"][0]
    assert req.url.path == "/asr"
    params = dict(req.url.params)
    assert params["path"] == "/media/TV/a.mkv"
    assert params["task"] == "translate"
    assert params["language"] == "fr"
    assert req.extensions["timeout"]["read"] == 123.0
    assert isinstance(result, tuple)
    assert result[0] == "1\n00:00:00,000 --> 00:00:01,000\nhi\n"
    assert result[1] is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_no_eligible_worker_raises_unavailable():
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    w_b = Worker("w_b", "b", "http://b:9000", level=1)
    pool, requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())}, eligible=False)
    with pytest.raises(subgen_client.SubgenUnavailable) as exc:
        await pool.status()
    assert str(exc.value) == "no eligible subgen worker"
    assert requests["w_a"] == []
    assert requests["w_b"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_zero_enabled_raises_no_enabled_worker():
    w_a = Worker("w_a", "a", "http://a:9000", state="disabled")
    w_b = Worker("w_b", "b", "http://b:9000", state="disabled")
    pool, _requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    with pytest.raises(subgen_client.SubgenUnavailable) as exc:
        await pool.status()
    assert str(exc.value) == "no enabled subgen worker"
    await pool.aclose()


@pytest.mark.asyncio
async def test_single_worker_has_no_eligibility_check():
    w = Worker("primary", "p", "http://p:9000")
    pool, requests = make_pool({"primary": (w, ok_handler())}, eligible=False)
    await pool.status()
    assert [r.url.path for r in requests["primary"]] == ["/status"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_one_enabled_one_disabled_not_multi_still_sends():
    w_on = Worker("primary", "p", "http://p:9000", state="active")
    w_off = Worker("w_a", "a", "http://a:9000", state="disabled")
    pool, requests = make_pool(
        {"primary": (w_on, ok_handler()), "w_a": (w_off, ok_handler())}, eligible=False
    )
    await pool.status()
    assert [r.url.path for r in requests["primary"]] == ["/status"]
    assert requests["w_a"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_post_config_two_workers_always_primary():
    w_p = Worker("primary", "p", "http://p:9000", state="paused")
    w_a = Worker("w_a", "a", "http://a:9000", state="active", level=1)
    pool, requests = make_pool({"primary": (w_p, ok_handler()), "w_a": (w_a, ok_handler())}, eligible=False)
    status_code, body = await pool.post_config(model="small", compute_type="float16")
    assert (status_code, body) == (200, {"status": "ok"})
    assert [r.url.path for r in requests["primary"]] == ["/config"]
    assert dict(requests["primary"][0].url.params) == {
        "model": "small",
        "compute_type": "float16",
    }
    assert requests["w_a"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_aclose_closes_all_clients():
    w_a = Worker("w_a", "a", "http://a:9000", level=1)
    w_b = Worker("w_b", "b", "http://b:9000", level=2)
    pool, _requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})
    await pool.aclose()
    assert pool.client("w_a")._client.is_closed
    assert pool.client("w_b")._client.is_closed


@pytest.mark.asyncio
async def test_aclose_continues_when_first_client_raises(monkeypatch):
    w_a = Worker("w_a", "a", "http://a:9000", level=1)
    w_b = Worker("w_b", "b", "http://b:9000", level=2)
    pool, _requests = make_pool({"w_a": (w_a, ok_handler()), "w_b": (w_b, ok_handler())})

    async def boom():
        raise RuntimeError("close failed")

    monkeypatch.setattr(pool.client("w_a"), "aclose", boom)
    await pool.aclose()
    assert not pool.client("w_a")._client.is_closed
    assert pool.client("w_b")._client.is_closed


@pytest.mark.asyncio
async def test_timeout_kwarg_forwarded_only_when_given():
    requests: list[httpx.Request] = []
    base = ok_handler()

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return base(req)

    client = SubgenClient(base_url="http://fake:9000")
    client._client = httpx.AsyncClient(
        base_url="http://fake:9000",
        transport=httpx.MockTransport(handler),
        timeout=client._client.timeout,
    )
    short = httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=3.0)

    await client.queue()
    assert requests[-1].extensions["timeout"]["read"] == 120.0
    await client.queue(timeout=short)
    assert requests[-1].extensions["timeout"]["read"] == 10.0

    await client.status()
    assert requests[-1].extensions["timeout"]["read"] == 120.0
    await client.status(timeout=short)
    assert requests[-1].extensions["timeout"]["read"] == 10.0

    requests.clear()
    await client.probe_capabilities(timeout=short)
    assert len(requests) == 2
    assert [r.url.path for r in requests] == ["/status", "/queue"]
    assert all(r.extensions["timeout"]["read"] == 10.0 for r in requests)
    await client.aclose()


def test_eligible_workers_filters_unmounted_and_orders_by_level_then_index(two_libraries):
    from subarr import subgen_pool

    w1 = Worker("w1", "1", "http://1:9000", level=2)
    w2 = Worker("w2", "2", "http://2:9000", level=1)
    w3 = Worker("w3", "3", "http://3:9000", level=1, path_overrides={"disk2": None})
    pool, _requests = make_pool(
        {
            "w1": (w1, ok_handler()),
            "w2": (w2, ok_handler()),
            "w3": (w3, ok_handler()),
        }
    )
    assert isinstance(pool, subgen_pool.SubgenPool)
    assert [w.id for w in pool.eligible_workers("@disk2/x")] == ["w2", "w1"]
    assert [w.id for w in pool.eligible_workers()] == ["w2", "w3", "w1"]


def test_translate_directory_keeps_trailing_slash(two_libraries):
    from subarr import subgen_pool

    w_b = Worker("w_b", "b", "http://b:9000", level=1, path_overrides={"disk2": "/x2"})
    pool, _requests = make_pool({"w_b": (w_b, ok_handler())})
    assert isinstance(pool, subgen_pool.SubgenPool)
    assert pool._translate("/media2/", w_b) == "/x2/"
    assert pool._translate("/media2/M/", w_b) == "/x2/M/"


def test_worker_and_client_unknown_id_raise_keyerror():
    w = Worker("primary", "p", "http://p:9000")
    pool, _requests = make_pool({"primary": (w, ok_handler())})
    with pytest.raises(KeyError):
        pool.worker("missing")
    with pytest.raises(KeyError):
        pool.client("missing")


@pytest.mark.asyncio
async def test_inactive_and_ineligible_workers_listed_first_do_not_end_the_search():
    # A skipped worker earlier in the list must not stop the scan of later ones.
    health = WorkerHealthBook()
    w_paused = Worker("w_paused", "p", "http://paused:9000", state="paused")
    w_down = Worker("w_down", "d", "http://down:9000")
    w_ok = Worker("w_ok", "o", "http://ok:9000")
    pool, requests = make_pool(
        {
            "w_paused": (w_paused, ok_handler()),
            "w_down": (w_down, ok_handler()),
            "w_ok": (w_ok, ok_handler()),
        },
        health=health,
    )
    health.record_probe("w_down", SubgenCapabilities.unreachable())
    assert [w.id for w in pool.eligible_workers()] == ["w_ok"]
    await pool.status()
    assert [r.url.path for r in requests["w_ok"]] == ["/status"]
    assert requests["w_paused"] == [] and requests["w_down"] == []
    await pool.aclose()


@pytest.mark.asyncio
async def test_select_worker_by_canonical_skips_worker_not_mounting_it(two_libraries):
    w_b = Worker("w_b", "b", "http://b:9000", level=1, path_overrides={"disk2": None})
    w_a = Worker("w_a", "a", "http://a:9000", level=2)
    pool, _ = make_pool({"w_b": (w_b, ok_handler()), "w_a": (w_a, ok_handler())})
    assert pool.select_worker(canonical="@disk2/M/b.mkv").id == "w_a"
    assert pool.select_worker(canonical="TV/a.mkv").id == "w_b"
    # An explicit canonical wins over a subgen_path given alongside it.
    assert pool.select_worker(canonical="@disk2/M/b.mkv", subgen_path="/media/TV/a.mkv").id == "w_a"
    await pool.aclose()


@pytest.mark.asyncio
async def test_detect_language_robust_default_chunk_params(two_libraries):
    w_a = Worker("w_a", "a", "http://a:9000")
    pool, requests = make_pool({"w_a": (w_a, ok_handler())})
    await pool.detect_language_robust("/media/TV/a.mkv")
    params = requests["w_a"][0].url.params
    assert (params["chunks"], params["chunk_length_s"]) == ("3", "30")
    assert "track" not in params
    await pool.aclose()


@pytest.mark.asyncio
async def test_accessors_return_what_the_pool_was_built_with():
    from subarr.subgen_pool import SubgenPool

    health = WorkerHealthBook()
    gens = object()
    w_a = Worker("w_a", "a", "http://a:9000")
    w_b = Worker("w_b", "b", "http://b:9000")
    pool = SubgenPool(
        [w_a, w_b],
        health=health,
        generations=gens,
        client_factory=lambda w: SubgenClient(base_url=w.url),
    )
    caps = SubgenCapabilities.unreachable()
    health.seed_caps("w_b", caps)
    assert pool.workers == (w_a, w_b)
    assert pool.health is health
    assert pool.generations is gens
    assert pool.worker("w_b") is w_b
    assert pool.caps("w_b") is caps
    assert pool.caps("w_a") is None
    await pool.aclose()
