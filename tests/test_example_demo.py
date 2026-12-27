"""The demo of `examples/demo` runs as the README says: copied into a scratch repository, without a
policy, with one harness."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.testing import FakeRunnerAdapter

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "demo"

WRONG = 'def greet(name: str) -> str:\n    return f"Hello, {name}!"\n'
RIGHT = 'def greet(name: str) -> str:\n    return f"Hello, {name.strip() or \'world\'}!"\n'


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _scratch(tmp_path: Path) -> Path:
    """The demo's tracked and to-be-tracked files as a repository of their own."""
    repo = tmp_path / "dop-demo"
    shutil.copytree(DEMO, repo, ignore=shutil.ignore_patterns("__pycache__", ".dopflow"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "demo")
    return repo


@pytest.fixture
def sessions() -> Iterator[list[SessionRequest]]:
    """A fake as the one harness: its first session misses the task, its second meets it. Both mark
    the task done on the board they find in their lane."""
    calls: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        calls.append(req)
        board = req.cwd / "tasks.yaml"
        board.write_text(board.read_text(encoding="utf-8").replace("status: ready", "status: done"), encoding="utf-8")
        (req.cwd / "greet.py").write_text(WRONG if len(calls) == 1 else RIGHT, encoding="utf-8")
        return SessionResult(ok=True, session_id="s-1", text=f"```json\n{json.dumps({})}\n```")

    register_harness("claude", lambda: FakeRunnerAdapter("claude", handler=handler))
    try:
        yield calls
    finally:
        unregister_harness("claude")


def test_dop_validate_accepts_the_demo() -> None:
    result = CliRunner().invoke(app, ["validate", str(DEMO / "workflow.yaml")])

    assert result.exit_code == 0, result.output


def test_the_demo_repairs_a_red_gate_and_lands_in_a_scratch_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sessions: list[SessionRequest]
) -> None:
    repo = _scratch(tmp_path)
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["run", "workflow.yaml"])

    assert result.exit_code == 0, result.output
    assert len(sessions) == 2  # the gate's repair edge
    first, repair = sessions
    assert "ignores surrounding whitespace" in first.prompt  # the task
    assert "tasks.yaml" in first.prompt  # the board is not the agent's to edit
    assert "test_greets_the_world_for_a_blank_name" in repair.prompt  # the gate's failure
    assert repair.resume_session_id == "s-1"
    assert first.model == FakeRunnerAdapter.default_model
    assert "tasks.yaml" not in _git(repo, "log", "-1", "--name-only", "--format=")
    assert _git(repo, "show", "main:greet.py") == RIGHT.strip()
    board = yaml.safe_load((repo / "tasks.yaml").read_text(encoding="utf-8"))
    assert [task["status"] for task in board["tasks"]] == ["done"]
    # what the run leaves in the checkout is its board write; its runtime directories are ignored
    assert _git(repo, "status", "--porcelain").split() == ["M", "tasks.yaml"]


def test_the_demo_workflow_is_small() -> None:
    assert len((DEMO / "workflow.yaml").read_text(encoding="utf-8").splitlines()) <= 60


def test_readme_runs_the_demo_first() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    quickstart = readme.split("## Quickstart", 1)[1].split("<!-- --8<-- [end:quickstart]", 1)[0]
    first_block = re.search(r"```bash\n(.*?)```", quickstart, re.DOTALL)
    assert first_block
    assert "examples/demo" in first_block[1]
    assert "git init" in first_block[1]
    assert "--harness" in first_block[1]
    assert "paid" in quickstart


def _readme_block() -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    found = re.search(r"## Quickstart.*?```bash\n(.*?)```", readme, re.DOTALL)
    assert found
    return found[1]


@pytest.mark.parametrize(("start", "tmpdir"), [("examples", None), (".", "/nonexistent")])
def test_a_failed_setup_step_of_the_readme_leaves_the_clone_alone(
    tmp_path: Path, start: str, tmpdir: str | None
) -> None:
    clone = tmp_path / "clone"
    shutil.copytree(DEMO, clone / "examples" / "demo", ignore=shutil.ignore_patterns("__pycache__", ".dopflow"))
    (clone / "notes.txt").write_text("committed\n", encoding="utf-8")
    _git(clone, "init", "-q", "-b", "main")
    _git(clone, "config", "user.email", "dop@example.invalid")
    _git(clone, "config", "user.name", "dop")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "clone")
    (clone / "notes.txt").write_text("the user's edit\n", encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (stubs / "uv").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    if tmpdir:
        env["TMPDIR"] = tmpdir
    before = _git(clone, "status", "--porcelain", "-uall"), _git(clone, "rev-parse", "HEAD")

    subprocess.run(["bash", "-c", _readme_block()], cwd=clone / start, env=env, check=False, capture_output=True)

    assert (_git(clone, "status", "--porcelain", "-uall"), _git(clone, "rev-parse", "HEAD")) == before
    assert not list(clone.glob("*/**/.git"))
