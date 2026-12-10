from __future__ import annotations

import httpx
import pytest

from subarr.subgen_client import SubgenCapabilities, SubgenClient

_QUEUE_OK = {"queued": [], "processing": []}


def _make_client(mock_transport: httpx.MockTransport) -> SubgenClient:
    c = SubgenClient(base_url="http://fake-subgen:9000")
    c._client = httpx.AsyncClient(
        base_url="http://fake-subgen:9000",
        transport=mock_transport,
    )
    return c


def _handler(*, status_code: int = 200, body=None, text: str | None = None, queue_status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            if text is not None:
                return httpx.Response(status_code, text=text)
            return httpx.Response(status_code, json=body)
        if request.url.path == "/queue":
            return httpx.Response(queue_status, json=_QUEUE_OK)
        return httpx.Response(404)

    return handler


async def _probe(handler) -> SubgenCapabilities:
    c = _make_client(httpx.MockTransport(handler))
    caps = await c.probe_capabilities()
    await c.aclose()
    return caps


def _assert_stable_ts(caps: SubgenCapabilities, expected: bool | None) -> None:
    assert caps.stable_ts is expected
    assert caps.to_dict()["stable_ts"] is expected


@pytest.mark.asyncio
async def test_a1_old_image_naming_stable_ts_is_true():
    caps = await _probe(
        _handler(body={"version": "Subgen 2026.08.1, stable-ts 2.19.1, faster-whisper 1.2.1 (Docker)"})
    )
    _assert_stable_ts(caps, True)


@pytest.mark.asyncio
async def test_a2_new_image_faster_whisper_only_is_false():
    caps = await _probe(_handler(body={"version": "Subgen 2026.12.4, faster-whisper 1.2.1 (Docker)"}))
    _assert_stable_ts(caps, False)
    assert caps.version == "2026.12.4"


@pytest.mark.asyncio
async def test_a3_letter_case_does_not_matter():
    caps = await _probe(_handler(body={"version": "Subgen 2026.08.1, Stable-TS 2.19.1 (Docker)"}))
    _assert_stable_ts(caps, True)


@pytest.mark.asyncio
async def test_a4_vanilla_subgen_without_queue_still_reads_stable_ts():
    caps = await _probe(
        _handler(
            body={"version": "Subgen 2026.08.1, stable-ts 2.19.1, faster-whisper 1.2.1 (Docker)"},
            queue_status=404,
        )
    )
    _assert_stable_ts(caps, True)


@pytest.mark.asyncio
async def test_a5_no_subgen_prefix_is_unknown():
    caps = await _probe(_handler(body={"version": "weird-build stable-ts"}))
    _assert_stable_ts(caps, None)


@pytest.mark.asyncio
async def test_a6_non_string_version_is_unknown():
    caps = await _probe(_handler(body={"version": 12}))
    _assert_stable_ts(caps, None)


@pytest.mark.asyncio
async def test_a7_missing_version_is_unknown():
    caps = await _probe(_handler(body={}))
    _assert_stable_ts(caps, None)


@pytest.mark.asyncio
async def test_a8_non_json_body_is_unknown():
    caps = await _probe(_handler(text="not json"))
    _assert_stable_ts(caps, None)


@pytest.mark.asyncio
async def test_a9_status_503_is_unreachable_and_unknown():
    caps = await _probe(_handler(status_code=503, body={}))
    _assert_stable_ts(caps, None)
    assert caps.reachable is False


@pytest.mark.asyncio
async def test_a10_connect_error_is_unreachable_and_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    caps = await _probe(handler)
    _assert_stable_ts(caps, None)
    assert caps.reachable is False


def test_a11_unreachable_constructor_carries_stable_ts_none():
    d = SubgenCapabilities.unreachable().to_dict()
    assert "stable_ts" in d
    assert d["stable_ts"] is None


@pytest.mark.asyncio
async def test_a12_version_naming_no_engine_is_unknown():
    caps = await _probe(_handler(body={"version": "Subgen 2026.12.4 (Docker)"}))
    _assert_stable_ts(caps, None)


@pytest.mark.asyncio
async def test_a13_later_faster_whisper_only_is_false():
    caps = await _probe(_handler(body={"version": "Subgen 2027.01.1, Faster-Whisper 1.3.0 (Docker)"}))
    _assert_stable_ts(caps, False)
