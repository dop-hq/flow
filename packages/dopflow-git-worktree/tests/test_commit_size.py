"""The size of a task's commit is journaled when the commit is made: the land flow's rebase replaces
that commit later, and git may drop the replaced one."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

from dopflow.engine import StepEngine
from dopflow.journal import EventJournal
from dopflow.report import build_report
from dopflow.schema import WorkflowSpec
from dopflow_git_worktree.workspace import GitWorktreeProvider

IDENT = "-c user.email=t@example.com -c user.name=t"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    (path / "README.md").write_text("hello\nworld\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def test_commit_stats_sums_the_commits_on_top_and_refuses_a_replaced_start(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    provider = GitWorktreeProvider(repo)
    ws = provider.acquire("lane-1", "main")
    start = _git(ws.path, "rev-parse", "HEAD")
    (ws.path / "a.py").write_text("1\n2\n3\n", encoding="utf-8")
    (ws.path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(ws.path, "add", "-A")
    _git(ws.path, "commit", "-q", "-m", "lane")
    head = _git(ws.path, "rev-parse", "HEAD")
    assert sorted(provider.commit_stats(ws, start, head) or []) == [("README.md", 0, 1), ("a.py", 3, 0)]
    (repo / "b.py").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main moves")
    _git(ws.path, "rebase", "-q", "main")
    rebased = _git(ws.path, "rev-parse", "HEAD")
    # the rebase replaced the lane commit: the new HEAD does not build on it
    assert provider.commit_stats(ws, head, rebased) is None


def test_the_report_keeps_the_size_of_a_commit_a_rebase_replaced(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    move_main = f"git -C {repo} {IDENT} commit -q --allow-empty -m 'main moves'"
    wf = WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "commit": {
                    "type": "exec",
                    "cmd": f"printf '1\\n2\\n' > a.py && git add -A && git {IDENT} commit -q -m 'T-1 change'",
                },
                "rebase": {"type": "exec", "cmd": f"{move_main} && git rebase -q main"},
            },
            "flows": {"build": [{"use": "commit"}, {"use": "rebase"}]},
        }
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=GitWorktreeProvider(repo), installed_harnesses=["claude"]
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok, outcome
    [task] = build_report(EventJournal(outcome.events_path.parent), repo=repo)["tasks"]
    commit = task["commit"]
    # the journaled commit hangs on no branch any more
    assert _git(repo, "branch", "--contains", commit["sha"]) == ""
    assert commit["size"] == {"files": 1, "added": 2, "deleted": 0}
