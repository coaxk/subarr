"""#111 — /api/vad/status + /api/vad/pull-model endpoints.

Each test says whether onnxruntime is present. CI installs the packages the
image ships, so its absence can no longer be assumed from the environment.
Without it, status reports that and pull-model 503s cleanly (the app keeps
working — it falls back to silencedetect).
"""

from __future__ import annotations

import sys
import types

import pytest


@pytest.fixture
def no_runtime(monkeypatch):
    # None in sys.modules makes `import onnxruntime` raise ImportError.
    monkeypatch.setitem(sys.modules, "onnxruntime", None)


@pytest.fixture
def with_runtime(monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))


def test_vad_status_without_runtime(app_with_stub, no_runtime):
    r = app_with_stub.get("/api/vad/status")
    assert r.status_code == 200
    body = r.json()
    assert {"enabled", "runtime_present", "model_present", "available", "model_path"} <= body.keys()
    assert body["runtime_present"] is False
    assert body["model_present"] is False
    assert body["available"] is False


def test_vad_status_with_runtime_but_no_model(app_with_stub, with_runtime):
    body = app_with_stub.get("/api/vad/status").json()
    assert body["runtime_present"] is True
    assert body["model_present"] is False
    assert body["available"] is False


def test_vad_pull_model_503_without_runtime(app_with_stub, no_runtime):
    r = app_with_stub.post("/api/vad/pull-model")
    assert r.status_code == 503


def test_vad_pull_model_with_runtime_returns_the_result(app_with_stub, with_runtime, monkeypatch):
    from subarr import vad

    monkeypatch.setattr(vad, "pull_model", lambda: {"status": "downloaded", "path": "/x"})
    r = app_with_stub.post("/api/vad/pull-model")
    assert r.status_code == 200
    assert r.json()["status"] == "downloaded"


def test_vad_config_toggle_persists_and_reflects(app_with_stub, tmp_path, monkeypatch):
    from subarr import config, config_store as cs

    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(tmp_path / "ov.json"))
    monkeypatch.delenv("SUBARR_VAD_ENABLED", raising=False)
    prior = config.settings.vad_enabled
    try:
        r = app_with_stub.post("/api/vad/config", json={"enabled": False})
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is False
        assert body["env_controlled"] is False
        assert cs.load_overrides().get("vad_enabled") is False  # persisted
    finally:
        object.__setattr__(config.settings, "vad_enabled", prior)
