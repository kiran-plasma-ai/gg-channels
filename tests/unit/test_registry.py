"""REGISTRY.md must match what the generator emits (drift is a stale doc)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.parent
SCRIPT = REPO_ROOT / "scripts" / "generate-registry.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_registry", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def generator():
    return _load_generator()


def test_registry_matches_generator(generator) -> None:
    """A hand-edited or forgotten REGISTRY.md fails this test."""
    committed = (REPO_ROOT / "REGISTRY.md").read_text()
    assert committed == generator.generate_registry()


def test_registry_lists_every_export(generator) -> None:
    """The ``Other`` fallback means no re-export silently disappears."""
    rendered = generator.generate_registry()
    for name in generator.get_re_exports():
        assert f"`{name}`" in rendered
