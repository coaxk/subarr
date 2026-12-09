"""#684: BazarrClient.movies_by_radarr_ids — the repeated `radarrid[]` lookup."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from subarr.integrations import IntegrationError
from subarr.integrations.bazarr import BazarrClient


def _client(handler):
    c = BazarrClient(base_url="http://bazarr.test:6767", api_key="k")
    asyncio.run(c._client.aclose())
    c._client = httpx.AsyncClient(base_url="http://bazarr.test:6767", transport=httpx.MockTransport(handler))
    return c


def test_empty_list_makes_no_request():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": []})

    out = asyncio.run(_client(handler).movies_by_radarr_ids([]))
    assert out == []
    assert seen == []


def test_non_int_ids_are_dropped():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": [{"radarrId": 3}]})

    out = asyncio.run(_client(handler).movies_by_radarr_ids([None, "7", True, 0.5, 3]))
    assert out == [{"radarrId": 3}]
    assert len(seen) == 1
    assert seen[0].url.params.get_list("radarrid[]") == ["3"]


def test_duplicates_removed_in_first_seen_order():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": []})

    asyncio.run(_client(handler).movies_by_radarr_ids([5, 3, 5, 3, 9]))
    assert len(seen) == 1
    assert seen[0].url.params.get_list("radarrid[]") == ["5", "3", "9"]


def test_250_ids_make_three_requests_of_100_100_50():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"data": []})

    ids = list(range(250))
    asyncio.run(_client(handler).movies_by_radarr_ids(ids))
    assert len(seen) == 3
    chunks = [[int(v) for v in r.url.params.get_list("radarrid[]")] for r in seen]
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert chunks == [ids[:100], ids[100:200], ids[200:]]
    for raw, chunk in zip(seen, chunks):
        assert raw.url.params.get_list("radarrid[]") == [str(i) for i in chunk]


def test_body_without_data_contributes_nothing():
    def handler(req):
        return httpx.Response(200, json={"total": 0})

    assert asyncio.run(_client(handler).movies_by_radarr_ids([1])) == []


def test_data_that_is_a_dict_contributes_nothing():
    def handler(req):
        return httpx.Response(200, json={"data": {"radarrId": 1}})

    assert asyncio.run(_client(handler).movies_by_radarr_ids([1])) == []


def test_body_that_is_a_list_contributes_nothing():
    def handler(req):
        return httpx.Response(200, json=[{"radarrId": 1}])

    assert asyncio.run(_client(handler).movies_by_radarr_ids([1])) == []


def test_500_raises_integration_error():
    def handler(req):
        return httpx.Response(500, text="boom")

    with pytest.raises(IntegrationError):
        asyncio.run(_client(handler).movies_by_radarr_ids([1]))


def test_same_id_returned_in_two_chunks_appears_twice():
    def handler(req):
        return httpx.Response(200, json={"data": [{"radarrId": 1}]})

    out = asyncio.run(_client(handler).movies_by_radarr_ids(list(range(1, 151))))
    assert out == [{"radarrId": 1}, {"radarrId": 1}]
