"""#674 / #679: GenerationStore persists per-worker generation and caps."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from subarr.migrate import run_migrations
from subarr.subgen_generations import GenerationStore


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "g.db"
    run_migrations(path)
    return path


def _store(db: Path) -> GenerationStore:
    return GenerationStore(db)


def test_get_unknown_is_zero(db: Path):
    gs = _store(db)
    assert gs.get("w") == 0
    gs.close()


def test_bump_increments_and_persists(db: Path):
    gs = _store(db)
    assert gs.bump("w") == 1
    assert gs.bump("w") == 2
    gs.close()
    gs2 = _store(db)
    assert gs2.get("w") == 2
    gs2.close()


def test_bump_all_bumps_each_including_new(db: Path):
    gs = _store(db)
    gs.bump_all(["primary", "w2"])
    assert (gs.get("primary"), gs.get("w2")) == (1, 1)
    gs.bump_all(["primary", "w2"])
    assert (gs.get("primary"), gs.get("w2")) == (2, 2)
    gs.close()


def test_bump_all_empty_is_noop(db: Path):
    gs = _store(db)
    gs.bump_all([])
    assert gs.get("w") == 0
    gs.close()


def test_save_caps_does_not_change_generation(db: Path):
    gs = _store(db)
    assert gs.bump("w") == 1
    gs.save_caps("w", "{}")
    assert gs.get("w") == 1
    gs.save_caps("unknown", "{}")
    assert gs.get("unknown") == 0
    assert gs.load_caps("unknown") == "{}"
    gs.close()


def test_caps_roundtrip_and_forget(db: Path):
    gs = _store(db)
    gs.save_caps("w", "{}")
    assert gs.load_caps("w") == "{}"
    gs.forget("w")
    assert gs.load_caps("w") is None
    assert gs.get("w") == 0
    gs.forget("unknown")
    gs.close()


def test_bump_is_atomic_under_threads(db: Path):
    gs = _store(db)
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        for _ in range(50):
            gs.bump("w")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert gs.get("w") == 400
    gs.close()
