"""requirements.txt is the hashed lock the Docker image installs from.

pyproject.toml says what subarr accepts, the lock says what the image ships.
These fail when the two disagree: a dependency added or a range moved without
re-running scripts/lock-requirements.sh.
"""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent


def _lock_entries(text: str) -> dict[str, tuple[Requirement, int]]:
    """{canonical name: (requirement, number of hashes)}"""
    entries = {}
    for block in re.split(r"\n(?=[A-Za-z0-9])", text):
        lines = [ln for ln in block.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        if not lines:
            continue
        req = Requirement(lines[0].rstrip("\\").strip())
        entries[canonicalize_name(req.name)] = (req, sum("--hash=sha256:" in ln for ln in lines))
    return entries


def _unsatisfied(requirements: list[str], entries: dict) -> list[str]:
    bad = []
    for raw in requirements:
        want = Requirement(raw)
        found = entries.get(canonicalize_name(want.name))
        if found is None:
            bad.append(f"{want.name}: not in the lock")
            continue
        version = next(iter(found[0].specifier)).version
        if not want.specifier.contains(version, prereleases=True):
            bad.append(f"{want.name}: lock has {version}, pyproject wants {want.specifier}")
    return bad


@pytest.fixture(scope="module")
def entries():
    return _lock_entries((ROOT / "requirements.txt").read_text(encoding="utf-8"))


def test_lock_satisfies_everything_the_image_needs(entries):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    script = (ROOT / "scripts" / "lock-requirements.sh").read_text(encoding="utf-8")
    extras = re.findall(r"--extra (\S+)", script)
    assert sorted(extras) == ["lid", "qe-onnx", "vad"]
    wanted = list(project["dependencies"])
    for extra in extras:
        wanted += project["optional-dependencies"][extra]
    assert _unsatisfied(wanted, entries) == [], "run scripts/lock-requirements.sh"


def test_every_entry_is_an_exact_pin_with_a_hash(entries):
    assert len(entries) > 30
    for name, (req, hashes) in entries.items():
        assert [s.operator for s in req.specifier] == ["=="], name
        assert hashes > 0, f"{name} has no hash"


def test_the_check_reports_missing_and_out_of_range():
    entries = _lock_entries("a==1.0 \\\n    --hash=sha256:00\nb==2.0 \\\n    --hash=sha256:00\n")
    assert _unsatisfied(["a>=1.0,<2.0"], entries) == []
    assert _unsatisfied(["b>=3.0", "c>=1"], entries) == [
        "b: lock has 2.0, pyproject wants >=3.0",
        "c: not in the lock",
    ]


def test_dockerfile_installs_only_from_the_lock():
    installs = re.findall(
        r"pip install [^\n]*", re.sub(r"(?m)^#.*$", "", (ROOT / "Dockerfile").read_text(encoding="utf-8"))
    )
    app = [i for i in installs if "--upgrade pip" not in i]
    assert len(app) == 2
    assert "--require-hashes -r requirements.txt" in app[0]
    assert "--no-deps ." in app[1]
