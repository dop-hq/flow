"""The docs site: generated references in sync, landing page status, CI build and publish."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _gen():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("gen_reference", ROOT / "scripts" / "gen_reference.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generated_references_are_in_sync() -> None:
    for path, text in _gen().pages().items():
        assert path.read_text(encoding="utf-8") == text, f"{path.name} is stale: run scripts/gen_reference.py"


def test_cli_and_format_references_cover_commands_and_schemas() -> None:
    cli = (ROOT / "docs/reference/cli.md").read_text(encoding="utf-8")
    assert "## `dop validate`" in cli
    fmt = (ROOT / "docs/reference/format.md").read_text(encoding="utf-8")
    assert "## workflow.yaml" in fmt and "## policy.yaml" in fmt


def test_nav_lists_generated_and_reference_pages() -> None:
    cfg = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))
    flat = str(cfg["project"]["nav"])
    for page in ("reference/format.md", "reference/cli.md", "reference/api.md", "reference/workflow.md"):
        assert page in flat


def test_landing_page_states_status_and_promises_no_benchmark() -> None:
    text = (ROOT / "docs/index.md").read_text(encoding="utf-8")
    assert "`0.x`" in text
    assert "provisional" in text
    assert "no benchmark" in text


def test_docs_workflow_builds_on_push_and_publishes_from_main() -> None:
    doc = yaml.safe_load((ROOT / ".github/workflows/docs.yml").read_text(encoding="utf-8"))
    assert "push" in doc[True]
    steps = "\n".join(s.get("run", "") for s in doc["jobs"]["build"]["steps"])
    assert "zensical build --strict" in steps
    assert "refs/heads/main" in doc["jobs"]["deploy"]["if"]
