"""The example workflows' commit modules commit with one `Dopflow: <task> | <run> | <joke>` trailer."""

import re
import shlex
import subprocess
from pathlib import Path

import pytest
from tracked_files import tracked

from dopflow.engine import render_template
from dopflow.schema import load_workflow

EXAMPLES = Path(__file__).parent.parent / "examples"
# The shipped examples are the tracked ones: an operator's untracked local
# workflow in examples/ is not an example a new user copies from.
COMMIT_MODULES = [
    (path.name, name)
    for path in tracked("examples/*.yaml")
    if path.parent == EXAMPLES and "flows:" in path.read_text()
    for name, mod in load_workflow(path).modules.items()
    if mod.cmd and "git commit" in mod.cmd
]
JOKE = re.compile(r"\S+ [A-Z][A-Za-z-]*: \S.*")  # an emoji, then a trailer-shaped line


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def test_examples_have_commit_modules() -> None:
    assert COMMIT_MODULES


@pytest.mark.parametrize(("workflow", "module"), COMMIT_MODULES)
def test_commit_module_adds_trailers(tmp_path: Path, workflow: str, module: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("a\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-qm", "init")
    (repo / "f.txt").write_text("b\n")

    cmd = load_workflow(EXAMPLES / workflow).modules[module].cmd
    ctx = {
        "task": {"id": "TASK-7", "title": "t"},
        "package": {"ids": "TASK-7"},
        "wave": {"id": "TASK-7"},
        "run": {"id": "20261211-0000-abcd"},
    }
    subprocess.run(["sh", "-c", render_template(cmd, ctx, quote=shlex.quote)],
                   cwd=repo, check=True)

    trailers = [t for t in _git(repo, "log", "-1", "--format=%(trailers:only,unfold)").splitlines() if t]
    assert len(trailers) == 1
    key, value = trailers[0].split(": ", 1)
    task, run, joke = value.split(" | ")
    assert (key, task, run) == ("Dopflow", "TASK-7", "20261211-0000-abcd")
    assert JOKE.fullmatch(joke), joke
