"""Phase H: documentation consistency checks.

Every environment variable read in backend/config.py must be documented in
docs/CONFIGURATION_REFERENCE.md and present in app/.env.example. The six Phase H
documents must exist and carry the required markers.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = APP_DIR.parent
CONFIG_PY = APP_DIR / "backend" / "config.py"
ENV_EXAMPLE = APP_DIR / ".env.example"
DOCS_DIR = REPO_DIR / "docs"
CONFIG_REF = DOCS_DIR / "CONFIGURATION_REFERENCE.md"

PHASE_H_DOCS = [
    "DATA_FLOW_AND_INVENTORY.md",
    "THREAT_MODEL_STRIDE.md",
    "RUNBOOK.md",
    "INCIDENT_TEMPLATE.md",
    "DPIA_STARTER.md",
    "CONFIGURATION_REFERENCE.md",
]

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _is_env_reader(func: ast.expr) -> bool:
    """True for os.getenv(...), os.environ.get(...), <mapping>.get("NAME"), or _env*(...)."""
    if isinstance(func, ast.Attribute):
        if func.attr == "getenv":
            return True
        if func.attr == "get":
            return True
        return False
    if isinstance(func, ast.Name):
        return func.id == "getenv" or func.id.startswith("_env")
    return False


def config_env_vars() -> set[str]:
    tree = ast.parse(CONFIG_PY.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args or not _is_env_reader(node.func):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str) and _ENV_NAME_RE.match(first.value):
            names.add(first.value)
    return names


def env_example_vars() -> set[str]:
    names: set[str] = set()
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", line)
        if m:
            names.add(m.group(1))
    return names


def test_config_parser_finds_known_variables() -> None:
    names = config_env_vars()
    # Guard against a parser that silently matches nothing.
    assert len(names) >= 50, sorted(names)
    for expected in ("ENV", "TRIAL_SECRET", "REDIS_URL", "MODERATION_MODEL", "CB_RECOVERY_TIMEOUT_S"):
        assert expected in names


def test_every_config_env_var_is_in_configuration_reference() -> None:
    ref = CONFIG_REF.read_text(encoding="utf-8")
    missing = sorted(n for n in config_env_vars() if f"`{n}`" not in ref)
    assert not missing, f"Missing from docs/CONFIGURATION_REFERENCE.md: {missing}"


def test_every_config_env_var_is_in_env_example() -> None:
    missing = sorted(config_env_vars() - env_example_vars())
    assert not missing, f"Missing from app/.env.example: {missing}"


@pytest.mark.parametrize("name", ["NEXT_PUBLIC_API_URL", "VITE_API_BASE_URL"])
def test_frontend_env_vars_documented(name: str) -> None:
    assert f"`{name}`" in CONFIG_REF.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", PHASE_H_DOCS)
def test_phase_h_doc_exists_and_non_empty(name: str) -> None:
    path = DOCS_DIR / name
    assert path.is_file(), f"missing {path}"
    assert path.read_text(encoding="utf-8").strip(), f"empty {path}"


def test_data_flow_doc_contains_mermaid_block() -> None:
    text = (DOCS_DIR / "DATA_FLOW_AND_INVENTORY.md").read_text(encoding="utf-8")
    assert re.search(r"^```mermaid\s*$", text, re.MULTILINE), "no mermaid block"
    assert "flowchart LR" in text


@pytest.mark.parametrize("name", ["DPIA_STARTER.md", "INCIDENT_TEMPLATE.md", "DATA_FLOW_AND_INVENTORY.md"])
def test_legal_review_markers_present(name: str) -> None:
    assert "[LEGAL-REVIEW]" in (DOCS_DIR / name).read_text(encoding="utf-8")
