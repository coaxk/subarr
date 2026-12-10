from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "deploy" / "templates"
_TEMPLATE_NAMES = [
    "tier1-no-docker.compose.yaml",
    "tier2-socket-proxy.compose.yaml",
    "tier3-config-mounts.compose.yaml",
]


@pytest.mark.parametrize("name", _TEMPLATE_NAMES)
def test_t1_template_does_not_contain_custom_regroup(name: str) -> None:
    text = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
    assert "CUSTOM_REGROUP" not in text


@pytest.mark.parametrize("name", _TEMPLATE_NAMES)
def test_t2_template_does_not_contain_v2_strongpad(name: str) -> None:
    text = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
    assert "v2-strongpad" not in text


@pytest.mark.parametrize("name", _TEMPLATE_NAMES)
def test_t3_subgen_environment_and_volumes_are_intact(name: str) -> None:
    text = (_TEMPLATES_DIR / name).read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    subgen = data["services"]["subgen"]
    assert subgen["environment"]["COMPUTE_TYPE"] == "float16"
    assert subgen["environment"]["MODEL_PATH"] == "/subgen/models"
    assert isinstance(subgen["volumes"], list)
    assert subgen["volumes"]


def test_t4_template_directory_holds_exactly_three_compose_files() -> None:
    names = sorted(p.name for p in _TEMPLATES_DIR.glob("*.compose.yaml"))
    assert names == sorted(_TEMPLATE_NAMES)
