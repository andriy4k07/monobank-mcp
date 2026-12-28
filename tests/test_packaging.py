"""Інваріанти пакування й repo-hygiene з QC-реєстру 28.12 (P-01, D-07)."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_pydantic_is_a_direct_dependency():
    """P-01: pydantic імпортується напряму у 8 файлах, але тягнувся лише через
    mcp — власний нижній пінг робить контракт явним."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = [dep.strip() for dep in data["project"]["dependencies"]]
    assert any(dep.startswith("pydantic>=") for dep in deps), deps


def test_handoff_notes_are_globally_ignored():
    """D-07: handoff/ та HANDOFF-*.md ховалися лише локальним .git/info/exclude —
    у свіжому клоні внутрішні нотатки можна було випадково закомітити."""
    lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert {"handoff/", "HANDOFF-*.md"} <= lines
