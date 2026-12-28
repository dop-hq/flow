"""Integration branch landing (`scheduler.land_branch`) and opt-in wave pull request steps.

Covers:
- AC #1: A workflow names an integration branch for its land flow; rebase, gate, and merge run in
  a worktree of that branch and never touch the base checkout, even when the base checkout is dirty.
- AC #2: Exec nodes create the branch and open a draft pull request at the start of a wave and set
  it ready after the last landing, with no pull request type in the engine.
- AC #3: The pull request body lists each task with run id, commit, cost, and review rounds, and
  each failed task as not landed.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from dopflow.engine import StepEngine, WaveRefused
from dopflow.journal import EventJournal
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow_git_worktree.workspace import GitError, GitWorktreeProvider
from dopflow_yaml.provider import YamlTaskProvider

REPO = Path(__file__).resolve().parents[1]
WAVE_PR_SCRIPT = REPO / "scripts" / "wave-pr.py"
COMMIT_SCRIPT = REPO / "scripts" / "commit.sh"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _tasks(path: Path, *ids: str) -> YamlTaskProvider:
    path.write_text(
        yaml.safe_dump({"tasks": [{"id": i, "title": f"Task {i}", "status": "ready"} for i in ids]}),
        encoding="utf-8",
    )
    return YamlTaskProvider(path)


def _fenced(payload: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(payload) + "\n```"


class _FakeHarness:
    name = "claude"
    supports_subagents = False

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[SessionRequest] = []

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        self.calls.append(req)
        return await self.handler(req)

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


# ------------------------------------------------------------------ schema validation


def test_land_branch_requires_scheduler_land() -> None:
    with pytest.raises(ValidationError, match="scheduler.land_branch requires scheduler.land"):
        WorkflowSpec.model_validate(
            {
                "name": "w",
                "scheduler": {"land_branch": "integration"},
                "modules": {"m": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "m"}]},
            }
        )


def test_land_branch_rejects_blank_value() -> None:
    with pytest.raises(ValidationError, match="land_branch"):
        WorkflowSpec.model_validate(
            {
                "name": "w",
                "scheduler": {"land": "land", "land_branch": "   "},
                "modules": {"m": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "m"}], "land": [{"use": "m"}]},
            }
        )


def test_land_branch_rejects_wave_placeholder_in_non_wave_workflow() -> None:
    with pytest.raises(ValidationError, match="wave"):
        WorkflowSpec.model_validate(
            {
                "name": "w",
                "scheduler": {"land": "land", "land_branch": "wave/{{wave.id}}"},
                "modules": {"m": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "m"}], "land": [{"use": "m"}]},
            }
        )


def test_land_branch_accepts_wave_placeholder_in_wave_workflow() -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "w",
            "scheduler": {"land": "land", "land_branch": "wave/{{wave.id}}"},
            "modules": {
                "work": {"type": "exec", "cmd": "true"},
                "merge": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "work"}],
                "land": [{"use": "merge"}],
            },
        }
    )
    assert wf.scheduler.land_branch == "wave/{{wave.id}}"


# ------------------------------------------------------------------ AC #1: dirty base checkout


def test_land_branch_lands_in_its_own_worktree_with_dirty_base_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base_head = _git(repo, "rev-parse", "HEAD")

    # Dirty the base checkout on the exact same file the lane will edit, plus an untracked file
    (repo / "README.md").write_text("operator uncommitted edit\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("operator scratch\n", encoding="utf-8")

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    wf = WorkflowSpec.model_validate(
        {
            "name": "int-branch-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "land_branch": "integration"},
            "modules": {
                "edit": {
                    "type": "exec",
                    "cmd": (
                        "printf '%s\\n' {{task.id}} >> README.md "
                        "&& git add README.md && git commit -q -m {{task.id}}"
                    ),
                },
                "rebase": {"type": "exec", "cmd": "git rebase {{base.ref}}"},
                "gate": {"type": "exec", "cmd": "grep -q {{task.id}} README.md"},
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git -C {{base.dir}} merge --ff-only {{lane.branch}}",
                },
                "base-gate": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "grep -q {{task.id}} {{base.dir}}/README.md",
                },
            },
            "flows": {
                "build": [{"use": "edit"}],
                "land": [
                    {"use": "rebase"},
                    {"use": "gate"},
                    {"use": "merge"},
                    {"use": "base-gate"},
                ],
            },
        }
    )

    ws = GitWorktreeProvider(repo)
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=ws, harness_override="claude")
    out1 = asyncio.run(engine.run(only_task="T-1"))
    out2 = asyncio.run(engine.run(only_task="T-2"))

    assert out1.ok and out1.landed, out1.error
    assert out2.ok and out2.landed, out2.error

    # Base checkout was never touched: same branch, same commit, same dirty edits
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(repo, "rev-parse", "HEAD") == base_head
    assert (repo / "README.md").read_text(encoding="utf-8") == "operator uncommitted edit\n"
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "operator scratch\n"

    # Both tasks landed on the integration branch
    log = _git(repo, "log", "--format=%s", "main..integration").splitlines()
    assert log == ["T-2", "T-1"]
    assert _git(repo, "show", "integration:README.md") == "base\nT-1\nT-2"


def test_acquire_branch_refuses_branch_checked_out_in_base_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ws = GitWorktreeProvider(repo)
    with pytest.raises(GitError, match="base checkout"):
        ws.acquire_branch("main", "HEAD")


# ------------------------------------------------------------------ AC #1 + #2 + #3: wave PR flow


def _install_fake_gh(bin_dir: Path, log_path: Path) -> None:
    """Install a fake `gh` CLI that records every invocation (args, cwd, --body-file, and branch
    commits at the moment of `pr ready`) as JSONL."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh = bin_dir / "gh"
    script = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
body = None
if "--body-file" in args:
    idx = args.index("--body-file")
    body = Path(args[idx + 1]).read_text(encoding="utf-8")
elif "--body" in args:
    idx = args.index("--body")
    body = args[idx + 1]

branch_commits = None
if args[:2] == ["pr", "ready"] and len(args) >= 3:
    proc = subprocess.run(
        ["git", "log", "--format=%s", f"main..{{args[2]}}"],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode == 0:
        branch_commits = proc.stdout.strip().splitlines()

rec = {{"args": args, "body": body, "cwd": os.getcwd(), "branch_commits": branch_commits}}
with Path({str(log_path)!r}).open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")

if args[:2] == ["pr", "create"]:
    print("https://example.invalid/org/repo/pull/42")
"""
    gh.write_text(script, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_creates_draft_pr_lands_tasks_updates_body_and_marks_ready_with_dirty_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    base_head = _git(repo, "rev-parse", "HEAD")

    # Dirty base checkout (just like wave 12's uncommitted edits)
    (repo / "README.md").write_text("dirty base edit\n", encoding="utf-8")

    # Install fake `gh` on PATH
    bin_dir = tmp_path / "bin"
    gh_log = tmp_path / "gh-calls.jsonl"
    _install_fake_gh(bin_dir, gh_log)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2", "T-FAIL")

    review_counts: dict[str, int] = {}

    async def handle_agent(req: SessionRequest) -> SessionResult:
        step = req.name.rsplit("-", 1)[0]
        task_id = req.env["DOP_TASK_ID"]
        if step == "implement":
            if task_id == "T-FAIL":
                return SessionResult(
                    ok=False,
                    session_id=f"s-{task_id}-impl",
                    error="intentional failure",
                    cost_usd=0.25,
                    tokens=100,
                )
            (req.cwd / f"{task_id}.txt").write_text(f"work for {task_id}\n", encoding="utf-8")
            return SessionResult(
                ok=True,
                session_id=f"s-{task_id}-impl",
                text="implemented",
                cost_usd=0.50 if task_id == "T-1" else 0.75,
                tokens=200,
            )
        if step == "review":
            review_counts[task_id] = review_counts.get(task_id, 0) + 1
            if task_id == "T-1" and review_counts[task_id] == 1:
                findings = [{"severity": "high", "file": "T-1.txt", "line": 1, "body": "fix once"}]
                return SessionResult(
                    ok=True,
                    session_id=f"s-{task_id}-rev-{review_counts[task_id]}",
                    text=_fenced({"review.findings": findings}),
                    cost_usd=0.20,
                    tokens=50,
                )
            return SessionResult(
                ok=True,
                session_id=f"s-{task_id}-rev-{review_counts[task_id]}",
                text=_fenced({"review.findings": []}),
                cost_usd=0.15,
                tokens=40,
            )
        return SessionResult(ok=True, session_id=f"s-{req.name}", text="ok")

    py = sys.executable
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-pr-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {
                "land": "land",
                "land_branch": "wave/{{wave.id}}",
            },
            "modules": {
                "open-pr": {
                    "type": "exec",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} open "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--base {{base.ref}} --branch {{wave.land_branch}}"
                    ),
                },
                "implement": {
                    "type": "agent",
                    "prompt": "implement {{task.id}}",
                },
                "review": {
                    "type": "agent",
                    "access": "read-only",
                    "prompt": "review {{task.id}}",
                    "outputs": ["review.findings"],
                },
                "commit": {
                    "type": "exec",
                    "cmd": f"sh {COMMIT_SCRIPT} {{{{task.id}}}} {{{{run.id}}}} {{{{task.title}}}}",
                },
                "rebase": {"type": "exec", "cmd": "git rebase {{base.ref}}"},
                "gate": {"type": "exec", "cmd": "true"},
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git -C {{base.dir}} merge --ff-only {{lane.branch}}",
                },
                "update-pr": {
                    "type": "exec",
                    "lock": "base",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} update "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--branch {{wave.land_branch}} --source-ref {{base.ref}} "
                        "--landed-run {{run.id}} --landed-commit $(git rev-parse HEAD)"
                    ),
                },
                "ready-pr": {
                    "type": "exec",
                    "lock": "base",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} ready "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--branch {{wave.land_branch}}"
                    ),
                },
            },
            "flows": {
                "build": [
                    {"use": "open-pr"},
                    {
                        "id": "build-lanes",
                        "type": "pool",
                        "items": "wave.units",
                        "concurrency": 1,
                        "run": "unit",
                    },
                ],
                "unit": [
                    {"use": "implement"},
                    {
                        "use": "review",
                        "on_findings": {"goto": "implement", "session": "resume", "max": 2},
                    },
                    {"use": "commit"},
                ],
                "land": [
                    {"use": "rebase"},
                    {"use": "gate"},
                    {"use": "merge"},
                    {"use": "update-pr", "when": "run.id != wave.id"},
                    {"use": "ready-pr", "when": "run.id == wave.id"},
                ],
            },
        }
    )

    ws = GitWorktreeProvider(repo)
    harness = _FakeHarness(handle_agent)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=ws,
        harness_factory=lambda name: harness,
        harness_override="claude",
    )
    outcome = asyncio.run(engine.run_wave())

    assert outcome.ok and outcome.landed, outcome.error
    wave_id = outcome.run_id
    integration_branch = f"wave/{wave_id}"

    # Base checkout was never touched
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(repo, "rev-parse", "HEAD") == base_head
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty base edit\n"

    # Integration branch holds both landed tasks' commits (and not T-FAIL)
    commits = _git(repo, "log", "--format=%s", f"main..{integration_branch}").splitlines()
    assert commits == ["Task T-2", "Task T-1"]

    # Check gh invocations: draft create -> edits -> ready
    calls = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line]
    assert calls[0]["args"][:2] == ["pr", "create"]
    assert "--draft" in calls[0]["args"]
    assert f"Wave {wave_id}" in calls[0]["args"]
    assert "--base" in calls[0]["args"] and "main" in calls[0]["args"]
    assert "--head" in calls[0]["args"] and integration_branch in calls[0]["args"]
    # Initial draft body lists the wave's tasks
    assert "T-1" in calls[0]["body"] and "T-2" in calls[0]["body"] and "T-FAIL" in calls[0]["body"]

    # One edit per landed unit (T-1, T-2) + one final edit in ready-pr
    edit_calls = [c for c in calls if c["args"][:2] == ["pr", "edit"]]
    assert len(edit_calls) == 3

    # Final forge call is `gh pr ready` after the last landing, when integration branch already has commits
    assert calls[-1]["args"][:2] == ["pr", "ready"]
    assert integration_branch in calls[-1]["args"]
    assert calls[-1]["branch_commits"] == ["Task T-2", "Task T-1"]

    # Final PR body (the edit right before `pr ready`)
    final_body = edit_calls[-1]["body"]
    by_unit = {u.unit_id: u for u in outcome.units}
    t1_sha = _git(repo, "log", "-1", "--grep=Task T-1", "--format=%h", integration_branch)
    t2_sha = _git(repo, "log", "-1", "--grep=Task T-2", "--format=%h", integration_branch)

    # AC #3: each task has run id, commit, cost, review rounds; failed task listed as not landed
    assert by_unit["T-1"].run_id and by_unit["T-1"].run_id in final_body
    assert by_unit["T-2"].run_id and by_unit["T-2"].run_id in final_body
    assert by_unit["T-FAIL"].run_id and by_unit["T-FAIL"].run_id in final_body
    assert t1_sha in final_body
    assert t2_sha in final_body
    # T-1 had 2 review rounds ($0.50*2 + $0.20 + $0.15 = $1.35); T-2 had 1 review round ($0.75 + $0.15 = $0.90)
    assert "$1.35" in final_body
    assert "$0.90" in final_body
    assert "$0.25" in final_body
    # Failed task is listed as not landed
    assert "not landed" in final_body
    for line in final_body.splitlines():
        if "| T-1 |" in line:
            assert "| landed |" in line and "| 2 |" in line
        if "| T-2 |" in line:
            assert "| landed |" in line and "| 1 |" in line
        if "| T-FAIL |" in line:
            assert "not landed" in line


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_no_land_does_not_mark_pr_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    gh_log = tmp_path / "gh-calls.jsonl"
    _install_fake_gh(bin_dir, gh_log)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    py = sys.executable
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-pr-noland",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "land_branch": "wave/{{wave.id}}"},
            "modules": {
                "open-pr": {
                    "type": "exec",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} open "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--base {{base.ref}} --branch {{wave.land_branch}}"
                    ),
                },
                "work": {
                    "type": "exec",
                    "cmd": "echo hi > a.txt && git add a.txt && git commit -q -m {{task.id}}",
                },
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git rebase -q {{base.ref}} && git -C {{base.dir}} merge --ff-only {{lane.branch}}",
                },
                "ready-pr": {
                    "type": "exec",
                    "lock": "base",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} ready "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--branch {{wave.land_branch}}"
                    ),
                },
            },
            "flows": {
                "build": [
                    {"use": "open-pr"},
                    {"id": "lanes", "type": "pool", "items": "wave.units", "concurrency": 1, "run": "unit"},
                ],
                "unit": [{"use": "work"}],
                "land": [
                    {"use": "merge"},
                    {"use": "ready-pr", "when": "run.id == wave.id"},
                ],
            },
        }
    )

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=GitWorktreeProvider(repo),
        harness_override="claude",
        land=False,
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok and not outcome.landed

    calls = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line]
    assert calls[0]["args"][:2] == ["pr", "create"]
    assert not any(c["args"][:2] == ["pr", "ready"] for c in calls)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_pr_body_shows_commit_without_commit_module_and_reports_unknown_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unit workflow without a `commit*` exec module still reports its landed commit SHA in the
    PR body, and a session with unknown cost (`cost_usd=None`) shows `unknown (1)`, not `—`."""
    repo = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    gh_log = tmp_path / "gh-calls.jsonl"
    _install_fake_gh(bin_dir, gh_log)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")

    async def handle_agent(req: SessionRequest) -> SessionResult:
        (req.cwd / "agent.txt").write_text("from agent\n", encoding="utf-8")
        _git(req.cwd, "add", "agent.txt")
        _git(req.cwd, "commit", "-q", "-m", "Agent direct commit")
        # cost_usd=None simulates a runner without reported cost (e.g. agy without policy prices)
        return SessionResult(ok=True, session_id="s-1", text="done", cost_usd=None, tokens=100)

    py = sys.executable
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-pr-no-commit-mod",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "land_branch": "wave/{{wave.id}}"},
            "modules": {
                "open-pr": {
                    "type": "exec",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} open "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--base {{base.ref}} --branch {{wave.land_branch}}"
                    ),
                },
                "implement": {"type": "agent", "prompt": "do {{task.id}}"},
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git rebase -q {{base.ref}} && git -C {{base.dir}} merge --ff-only {{lane.branch}}",
                },
                "ready-pr": {
                    "type": "exec",
                    "lock": "base",
                    "cmd": (
                        f"{py} {WAVE_PR_SCRIPT} ready "
                        "--runs-dir {{runs.dir}} --wave {{wave.id}} "
                        "--branch {{wave.land_branch}}"
                    ),
                },
            },
            "flows": {
                "build": [
                    {"use": "open-pr"},
                    {"id": "lanes", "type": "pool", "items": "wave.units", "concurrency": 1, "run": "unit"},
                ],
                "unit": [{"use": "implement"}],
                "land": [
                    {"use": "merge"},
                    {"use": "ready-pr", "when": "run.id == wave.id"},
                ],
            },
        }
    )

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=GitWorktreeProvider(repo),
        harness_factory=lambda name: _FakeHarness(handle_agent),
        harness_override="claude",
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok and outcome.landed, outcome.error

    integration_branch = f"wave/{outcome.run_id}"
    landed_sha = _git(repo, "rev-parse", "--short=7", integration_branch)

    calls = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line]
    edit_calls = [c for c in calls if c["args"][:2] == ["pr", "edit"]]
    final_body = edit_calls[-1]["body"]
    assert landed_sha in final_body
    assert "unknown (1)" in final_body


def test_wave_refuses_land_branch_checked_out_in_base_before_starting(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-bad-branch",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "land_branch": "main"},
            "modules": {
                "work": {"type": "exec", "cmd": "true"},
                "merge": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "work"}],
                "land": [{"use": "merge"}],
            },
        }
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=GitWorktreeProvider(repo), harness_override="claude"
    )
    with pytest.raises(WaveRefused, match="base checkout"):
        asyncio.run(engine.run_wave())
    # Nothing was journaled
    assert not list((tmp_path / "runs").glob("*/events.jsonl"))


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_terminates_cleanly_if_acquire_branch_fails_at_land(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1")
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-land-fail",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "land_branch": "wave/{{wave.id}}"},
            "modules": {
                "work": {"type": "exec", "cmd": "echo x > a.txt && git add a.txt && git commit -q -m x"},
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git rebase -q {{base.ref}} && git -C {{base.dir}} merge --ff-only {{lane.branch}}",
                },
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "work"}],
                "land": [{"use": "merge"}],
            },
        }
    )

    class _FailingBranchWS(GitWorktreeProvider):
        def acquire_branch(self, branch: str, base_ref: str) -> Any:
            raise GitError("simulated worktree failure")

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=_FailingBranchWS(repo),
        harness_override="claude",
    )
    outcome = asyncio.run(engine.run_wave())
    assert not outcome.ok and not outcome.landed
    assert outcome.state.status == "failed"
    assert "simulated worktree failure" in (outcome.error or "")
    # Wave journal recorded RunCompletedEvent (not stuck as interrupted)
    assert EventJournal(outcome.events_path.parent).reconstruct().status == "failed"


def test_wave_pr_respects_repo_cwd_and_surfaces_git_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    bin_dir = tmp_path / "bin"
    gh_log = tmp_path / "gh-calls.jsonl"
    _install_fake_gh(bin_dir, gh_log)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    runs_dir = tmp_path / "runs"
    wave_dir = runs_dir / "w-1"
    wave_dir.mkdir(parents=True)
    (wave_dir / "events.jsonl").write_text(
        json.dumps({"event": "run_started", "run_id": "w-1", "workflow": "w", "entry": "build", "wave_units": ["T-1"]})
        + "\n",
        encoding="utf-8",
    )

    # Run from `other_dir` with `--repo repo`: git and gh must run in `repo`
    proc = subprocess.run(
        [
            sys.executable,
            str(WAVE_PR_SCRIPT),
            "open",
            "--runs-dir",
            str(runs_dir),
            "--wave",
            "w-1",
            "--repo",
            str(repo),
            "--base",
            "main",
            "--branch",
            "wave/w-1",
        ],
        cwd=str(other_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _git(repo, "rev-parse", "--verify", "refs/heads/wave/w-1")
    calls = [json.loads(line) for line in gh_log.read_text(encoding="utf-8").splitlines() if line]
    assert Path(calls[0]["cwd"]).resolve() == repo.resolve()

    # Failing git command surfaces stderr cleanly without a Python traceback
    bad = subprocess.run(
        [
            sys.executable,
            str(WAVE_PR_SCRIPT),
            "open",
            "--runs-dir",
            str(runs_dir),
            "--wave",
            "w-1",
            "--repo",
            str(repo),
            "--base",
            "nonexistent-ref",
            "--branch",
            "wave/w-bad",
        ],
        cwd=str(other_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "git branch wave/w-bad failed" in bad.stderr
    assert "not a valid object name" in bad.stderr
    assert "Traceback" not in bad.stderr
