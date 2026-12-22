"""The CI workflow gates every push and pull request on the lowest and newest Python."""

from pathlib import Path

import yaml
from tracked_files import REPO, tracked

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _runs() -> str:
    doc = yaml.safe_load(CI.read_text())
    return "\n".join(
        s.get("run", "") for j in doc["jobs"].values() for s in j["steps"]
    )


def test_triggers_on_push_and_pull_request() -> None:
    doc = yaml.safe_load(CI.read_text())
    assert {"push", "pull_request"} <= set(doc[True])  # YAML parses `on` as True


def test_runs_every_check() -> None:
    runs = _runs()
    for cmd in ("pytest", "ruff check", "mypy", "dop validate"):
        assert cmd in runs
    for example in tracked("examples/*.yaml"):
        if example.name.startswith("policy"):
            continue
        if "entry" in yaml.safe_load(example.read_text()):
            assert example.relative_to(REPO).as_posix() in runs


def test_matrix_spans_lowest_and_newest_python() -> None:
    doc = yaml.safe_load(CI.read_text())
    versions = doc["jobs"]["check"]["strategy"]["matrix"]["python-version"]
    requires = yaml.safe_load(  # lowest supported version from pyproject
        "v: " + next(
            line.split("=", 1)[1].strip().strip('"')
            for line in (ROOT / "pyproject.toml").read_text().splitlines()
            if line.startswith("requires-python")
        ).lstrip(">=")
    )["v"]
    assert str(versions[0]) == str(requires)
    # The newest Python the lock has wheels for (cp314 for cel-expr-python); bump with the lock.
    assert str(versions[-1]) == "3.14"
    assert len(versions) >= 2


def test_ci_syncs_from_the_lock() -> None:
    assert "uv sync --locked" in _runs()


def test_readme_shows_status_badge() -> None:
    assert "actions/workflows/ci.yml/badge.svg" in (ROOT / "README.md").read_text()
