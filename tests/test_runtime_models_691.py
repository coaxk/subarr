"""#691: capabilities.runtime_models — the model names subgen accepts for a live switch.

Probe edge cases:
  1. a plain list of names is kept in subgen's order;
  2. an empty list is () and is not None (cannot switch models at all);
  3. an absent key is None (older builds do not publish the list);
  4. a non-list value (None, a string, a dict, a number) is None;
  5. non-string and blank members are dropped;
  6. surrounding whitespace is stripped;
  7. names containing a slash are dropped;
  8. names containing whitespace are dropped;
  9. duplicates are dropped, first occurrence wins;
 10. to_dict() carries runtime_models and unreachable() leaves it None.

detect edge cases:
 11. GPU path returns the names as a list;
 12. no-GPU path returns the names as a list;
 13. runtime_models=None reports None;
 14. runtime_models=() reports [];
 15. an unreachable probe reports None;
 16. no probe at all reports None.
"""

from __future__ import annotations

import dataclasses

import httpx
import pytest
from fastapi.testclient import TestClient

from subarr.subgen_client import SubgenCapabilities, SubgenClient


def _make_client(mock_transport: httpx.MockTransport) -> SubgenClient:
    """Build a SubgenClient backed by a mocked transport."""
    c = SubgenClient(base_url="http://fake-subgen:9000")
    c._client = httpx.AsyncClient(
        base_url="http://fake-subgen:9000",
        transport=mock_transport,
    )
    return c


def _caps_handler(caps: dict | None):
    """A patched-subgen transport whose /queue carries `caps` (omitted if None)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json={"version": "Subgen 2026.08.1, stable-ts 2.19.1 (docker)"})
        if request.url.path == "/queue":
            body = {"queued": [], "processing": [], "idle": True}
            if caps is not None:
                body["capabilities"] = caps
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    return handler


async def _probe(caps: dict | None):
    c = _make_client(httpx.MockTransport(_caps_handler(caps)))
    out = await c.probe_capabilities()
    await c.aclose()
    return out


@pytest.mark.asyncio
async def test_runtime_models_kept_in_subgen_order():
    caps = await _probe({"runtime_models": ["tiny.en", "tiny", "turbo"]})
    assert caps.runtime_models == ("tiny.en", "tiny", "turbo")


@pytest.mark.asyncio
async def test_empty_runtime_models_is_empty_tuple_not_none():
    caps = await _probe({"runtime_models": []})
    assert caps.runtime_models == ()
    assert caps.runtime_models is not None


@pytest.mark.asyncio
async def test_absent_runtime_models_is_none():
    caps = await _probe({"audio_language_override": True})
    assert caps.runtime_models is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, "tiny", {"tiny": 1}, 5])
async def test_non_list_runtime_models_is_none(raw):
    caps = await _probe({"runtime_models": raw})
    assert caps.runtime_models is None


@pytest.mark.asyncio
async def test_invalid_members_and_duplicates_are_dropped():
    caps = await _probe({"runtime_models": ["tiny", 5, "", "  ", None, "base"]})
    assert caps.runtime_models == ("tiny", "base")


@pytest.mark.asyncio
async def test_member_is_stripped():
    caps = await _probe({"runtime_models": [" small "]})
    assert caps.runtime_models == ("small",)


@pytest.mark.asyncio
async def test_member_with_slash_is_dropped():
    caps = await _probe({"runtime_models": ["Systran/faster-whisper-large-v3", "large-v3"]})
    assert caps.runtime_models == ("large-v3",)


@pytest.mark.asyncio
async def test_member_with_whitespace_is_dropped():
    caps = await _probe({"runtime_models": ["large v3", "medium"]})
    assert caps.runtime_models == ("medium",)


@pytest.mark.asyncio
async def test_later_duplicates_are_dropped():
    caps = await _probe({"runtime_models": ["tiny", "base", "tiny"]})
    assert caps.runtime_models == ("tiny", "base")


@pytest.mark.asyncio
async def test_to_dict_carries_runtime_models_and_unreachable_is_none():
    caps = await _probe({"runtime_models": ["tiny"]})
    assert caps.to_dict()["runtime_models"] == ("tiny",)
    assert SubgenCapabilities.unreachable().runtime_models is None


@pytest.fixture()
def client(subarr_env, monkeypatch):
    from subarr.app import app

    with TestClient(app) as c:
        yield c


def _caps_with(runtime_models):
    return dataclasses.replace(
        SubgenCapabilities.unreachable(), reachable=True, runtime_models=runtime_models
    )


def test_detect_reports_runtime_models_on_gpu_path(client, monkeypatch):
    import subarr.routers.subgen_setup as ss

    async def fake_smi():
        return "NVIDIA GeForce RTX 3060, 12288, 4343, 8.6, 610.52"

    monkeypatch.setattr(ss, "_run_local_smi", fake_smi)
    monkeypatch.setattr(client.app.state, "subgen_caps", _caps_with(("tiny", "turbo")), raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["tier"] == "smi"
    assert d["runtime_models"] == ["tiny", "turbo"]


def test_detect_reports_runtime_models_on_no_gpu_path(client, monkeypatch):
    import subarr.routers.subgen_setup as ss

    async def no_smi():
        return None

    async def runtime_no(app):
        return False

    monkeypatch.setattr(ss, "_run_local_smi", no_smi)
    monkeypatch.setattr(ss, "_nvidia_runtime", runtime_no)
    monkeypatch.setattr(client.app.state, "subgen_caps", _caps_with(("tiny", "turbo")), raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["tier"] == "manual"
    assert d["runtime_models"] == ["tiny", "turbo"]


def test_detect_reports_none_when_runtime_models_none(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "subgen_caps", _caps_with(None), raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["runtime_models"] is None


def test_detect_reports_empty_list_when_runtime_models_empty(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "subgen_caps", _caps_with(()), raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["runtime_models"] == []


def test_detect_reports_none_when_subgen_unreachable(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "subgen_caps", SubgenCapabilities.unreachable(), raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["runtime_models"] is None


def test_detect_reports_none_without_a_probe(client, monkeypatch):
    monkeypatch.setattr(client.app.state, "subgen_caps", None, raising=False)
    d = client.get("/api/subgen-setup/detect").json()
    assert d["runtime_models"] is None
