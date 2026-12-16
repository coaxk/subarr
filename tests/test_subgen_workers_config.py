"""Worker config model and persistence (#674, #679)."""

from __future__ import annotations

import importlib
import json
import re

import pytest


@pytest.fixture
def store(monkeypatch, tmp_path, subarr_env):
    path = tmp_path / "overrides.json"
    monkeypatch.setenv("SUBARR_CONFIG_STORE", str(path))
    from subarr import config

    importlib.reload(config)
    return path


def _full_entry(**kw):
    d = {"id": "w2", "name": "W2", "url": "http://w2:9000"}
    d.update(kw)
    return d


def test_no_store_gives_only_primary_from_settings(store):
    from subarr.subgen_workers import Worker, WorkerRegistry

    reg = WorkerRegistry()
    assert reg.workers == (Worker("primary", "subgen", "http://subgen.test:9000"),)


def test_primary_url_ignores_stored_url(store):
    from subarr.subgen_workers import WorkerRegistry

    store.write_text(json.dumps({"subgen_workers": [{"id": "primary", "url": "http://evil:1"}]}))
    reg = WorkerRegistry()
    assert reg.workers[0].url == "http://subgen.test:9000"


def test_env_subgen_url_wins(store, monkeypatch):
    from subarr import config
    from subarr.subgen_workers import WorkerRegistry

    reg = WorkerRegistry()
    assert reg.workers[0].url == "http://subgen.test:9000"
    monkeypatch.setenv("SUBGEN_URL", "http://other.test:9100")
    importlib.reload(config)
    reg.reload()
    assert reg.workers[0].url == "http://other.test:9100"


def test_extra_worker_roundtrip_preserves_order_and_fields(store):
    from subarr import config
    from subarr.subgen_workers import Worker, WorkerRegistry

    primary = Worker("primary", "subgen", config.settings.subgen_url)
    w2 = Worker(
        "w2",
        "w2",
        "http://w2:9000",
        state="paused",
        level=2,
        offline_policy="keep",
        path_overrides={"disk2": None, "": "/data"},
        remove_when_drained=True,
    )
    reg = WorkerRegistry()
    reg.replace([primary, w2])
    again = WorkerRegistry()
    assert again.workers == (primary, w2)


def test_primary_can_be_reordered_after_extra(store):
    from subarr.subgen_workers import WorkerRegistry

    store.write_text(
        json.dumps(
            {
                "subgen_workers": [
                    {"id": "w2", "url": "http://w2:9000"},
                    {"id": "primary"},
                ]
            }
        )
    )
    assert tuple(w.id for w in WorkerRegistry().workers) == ("w2", "primary")


def test_primary_missing_from_list_is_inserted_first(store):
    from subarr.subgen_workers import WorkerRegistry

    store.write_text(json.dumps({"subgen_workers": [{"id": "w2", "url": "http://w2:9000"}]}))
    assert tuple(w.id for w in WorkerRegistry().workers) == ("primary", "w2")


def test_entry_without_id_gets_an_eight_char_hex_id(store):
    from subarr.subgen_workers import parse_workers

    workers = parse_workers([{"url": "http://w2:9000"}], primary_url="http://p:9000")
    extra = [w for w in workers if not w.is_primary]
    assert len(extra) == 1
    assert re.fullmatch(r"[0-9a-f]{8}", extra[0].id)


def test_unreadable_store_after_good_load_keeps_loaded_workers(store, monkeypatch):
    from subarr import config_store
    from subarr.subgen_workers import WorkerRegistry

    store.write_text(json.dumps({"subgen_workers": [{"id": "w2", "url": "http://w2:9000"}]}))
    reg = WorkerRegistry()
    assert tuple(w.id for w in reg.workers) == ("primary", "w2")
    monkeypatch.setattr(config_store, "load_overrides_result", lambda: ({}, False))
    reg.reload()
    assert tuple(w.id for w in reg.workers) == ("primary", "w2")


def test_unreadable_store_on_first_load_is_primary_only(store, monkeypatch):
    from subarr import config_store
    from subarr.subgen_workers import WorkerRegistry

    monkeypatch.setattr(config_store, "load_overrides_result", lambda: ({}, False))
    reg = WorkerRegistry()
    assert tuple(w.id for w in reg.workers) == ("primary",)
    assert reg.workers[0].url == "http://subgen.test:9000"


def test_corrupt_store_is_not_read_ok(store):
    from subarr.subgen_workers import load_workers

    store.write_text("{ not valid json")
    workers, ok = load_workers()
    assert ok is False
    assert tuple(w.id for w in workers) == ("primary",)


def test_stored_subgen_workers_failing_validation_falls_back(store):
    from subarr.subgen_workers import WorkerRegistry, load_workers

    store.write_text(json.dumps({"subgen_workers": [{"id": "w2", "url": "ftp://bad"}]}))
    reg = WorkerRegistry()
    assert tuple(w.id for w in reg.workers) == ("primary",)
    _, ok = load_workers()
    assert ok is False


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param([_full_entry(level=0)], id="level_0"),
        pytest.param([_full_entry(level=-1)], id="level_negative"),
        pytest.param([_full_entry(level="1")], id="level_str"),
        pytest.param([_full_entry(level=True)], id="level_bool"),
        pytest.param([_full_entry(state="paused2")], id="bad_state"),
        pytest.param([_full_entry(offline_policy="kept")], id="bad_policy"),
        pytest.param([_full_entry(url="ftp://x")], id="bad_scheme"),
        pytest.param([_full_entry(url="")], id="empty_url"),
        pytest.param([_full_entry(url="http://")], id="no_host"),
        pytest.param([{"id": "w2"}], id="missing_url"),
        pytest.param([_full_entry(path_overrides={"": ""})], id="override_empty_value"),
        pytest.param([_full_entry(path_overrides={"": 5})], id="override_non_str_value"),
        pytest.param([_full_entry(path_overrides={3: "/x"})], id="override_int_key"),
        pytest.param(
            [
                {"id": "w2", "url": "http://w2:9000"},
                {"id": "w2", "url": "http://w3:9000"},
            ],
            id="duplicate_id",
        ),
        pytest.param([{"id": "primary"}, {"id": "primary"}], id="two_primary"),
        pytest.param("not-a-list", id="raw_not_list"),
        pytest.param(["not-a-dict"], id="entry_not_dict"),
        pytest.param([_full_entry(name="  ")], id="blank_name"),
        pytest.param([_full_entry(remove_when_drained="yes")], id="remove_when_drained_str"),
    ],
)
def test_invalid_entries_raise_worker_config_error(store, raw):
    from subarr.subgen_workers import WorkerConfigError, parse_workers

    with pytest.raises(WorkerConfigError):
        parse_workers(raw, primary_url="http://p:9000")


def test_level_one_is_accepted(store):
    from subarr.subgen_workers import parse_workers

    workers = parse_workers([_full_entry(level=1)], primary_url="http://p:9000")
    extra = next(w for w in workers if w.id == "w2")
    assert extra.level == 1


def test_url_trailing_slash_is_stripped(store):
    from subarr.subgen_workers import parse_workers

    workers = parse_workers([_full_entry(url="http://w2:9000/")], primary_url="http://p:9000")
    extra = next(w for w in workers if w.id == "w2")
    assert extra.url == "http://w2:9000"


def test_storage_helpers(store):
    from subarr.subgen_workers import owner_worker_id, storage_worker_id

    assert storage_worker_id("primary") is None
    assert storage_worker_id(None) is None
    assert storage_worker_id("w2") == "w2"
    assert owner_worker_id(None) == "primary"
    assert owner_worker_id("w2") == "w2"


def test_replace_invalid_worker_leaves_store_and_memory_unchanged(store):
    from subarr import config
    from subarr.subgen_workers import Worker, WorkerConfigError, WorkerRegistry

    primary = Worker("primary", "subgen", config.settings.subgen_url)
    w2 = Worker("w2", "w2", "http://w2:9000")
    reg = WorkerRegistry()
    reg.replace([primary, w2])
    before = store.read_bytes()
    with pytest.raises(WorkerConfigError):
        reg.replace([primary, Worker("bad", "bad", "ftp://bad")])
    assert store.read_bytes() == before
    assert reg.workers == (primary, w2)


def test_replace_save_error_propagates_and_leaves_memory_unchanged(store, monkeypatch):
    from subarr import config_store
    from subarr.subgen_workers import Worker, WorkerRegistry

    reg = WorkerRegistry()
    before = reg.workers

    def _boom(*args, **kwargs):
        raise config_store.ConfigStoreError("boom")

    monkeypatch.setattr(config_store, "save_override", _boom)
    with pytest.raises(config_store.ConfigStoreError):
        reg.replace([before[0], Worker("w2", "w2", "http://w2:9000")])
    assert reg.workers == before


def test_worker_to_dict_omits_url_only_for_primary(store):
    from subarr.subgen_workers import Worker, worker_to_dict

    primary = Worker("primary", "subgen", "http://p:9000")
    d = worker_to_dict(primary)
    assert "url" not in d
    assert d == {
        "id": "primary",
        "name": "subgen",
        "state": "active",
        "level": 1,
        "offline_policy": "hand_off",
        "path_overrides": {},
        "remove_when_drained": False,
    }
    w2 = Worker("w2", "w2", "http://w2:9000")
    assert worker_to_dict(w2)["url"] == "http://w2:9000"


def test_worker_properties(store):
    from subarr.subgen_workers import STATES, Worker

    for state in STATES:
        w = Worker("w2", "w2", "http://w2:9000", state=state)
        assert w.enabled is (state != "disabled")
        assert w.takes_new_work is (state == "active")


def test_config_load_ignores_subgen_workers_key(store):
    from subarr import config

    store.write_text(json.dumps({"subgen_workers": [{"id": "w2", "url": "http://w2:9000"}]}))
    loaded = config.load()
    assert loaded.subgen_url == "http://subgen.test:9000"
    assert config.settings.subgen_url == "http://subgen.test:9000"


def test_get_unknown_worker_raises_key_error(store):
    from subarr.subgen_workers import WorkerRegistry

    reg = WorkerRegistry()
    with pytest.raises(KeyError):
        reg.get("nope")
