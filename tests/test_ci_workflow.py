"""The CI workflow gates every push and pull request on every Python from the lowest to the newest, and
runs the suite in parallel."""

import re
import tomllib
from pathlib import Path

import pytest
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
    lowest, newest = (int(str(v).removeprefix("3.")) for v in (versions[0], versions[-1]))
    assert [str(v) for v in versions] == [f"3.{minor}" for minor in range(lowest, newest + 1)]


def test_the_suite_runs_in_parallel_on_a_fixed_number_of_workers() -> None:
    options = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    assert options["addopts"] == ["-n", "4"]  # not one per core: lanes share a machine
    assert "uv run pytest -q\n" in _runs() + "\n"  # no option of CI's own overrides it


def test_ci_syncs_from_the_lock() -> None:
    assert "uv sync --locked" in _runs()


def test_readme_shows_status_badge() -> None:
    assert "actions/workflows/ci.yml/badge.svg" in (ROOT / "README.md").read_text()


def _linted(text: str) -> list[set[str]]:
    """The paths of each `ruff check` command in `text`."""
    calls = re.findall(r"ruff check((?:[ ]+(?:--[\w-]+|[\w./]+))+)", text)
    return [{arg for arg in call.split() if not arg.startswith("--")} for call in calls]


@pytest.mark.parametrize(
    "file",
    [
        "scripts/gate.sh",
        "CONTRIBUTING.md",
        "AGENTS.md",
        "prompts/implement.md",
        "prompts/repair-base.md",
        "prompts/repair-lane.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".claude/skills/write-plugin/SKILL.md",
    ],
)
def test_every_stated_lint_command_covers_what_ci_lints(file: str) -> None:
    (ci,) = _linted(_runs())
    stated = _linted((REPO / file).read_text(encoding="utf-8"))
    assert stated and all(paths == ci for paths in stated), stated
