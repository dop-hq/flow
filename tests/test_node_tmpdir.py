"""Every node attempt runs with its own TMPDIR outside the repository tree, cleaned up when the
node ends, and receives any environment variables declared on its Workspace."""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.lane_env import lane_environment
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Task, Workspace
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


class _Tasks:
    name = "fake"

    def list_ready(self, **kwargs: Any) -> list[Task]:
        return [self.get_task("TASK-7")]

    def get_task(self, task_id: str) -> Task:
        return Task(id="TASK-7", title="t", description="d", tier="standard")

    def set_status(self, *a: Any, **k: Any) -> None:
        pass

    add_labels = remove_labels = add_comment = set_status


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    return path


def _use_os_tempdir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve `tempfile.gettempdir()` to the OS temp dir even if an outer process set `TMPDIR`
    inside a repository."""
    if os.name == "posix":
        for var in ("TMPDIR", "TEMP", "TMP"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(tempfile, "tempdir", None)


def _git_toplevel(cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def test_each_exec_node_gets_its_own_tmpdir_outside_repo_and_cleans_it_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_os_tempdir(monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    seen: list[tuple[Path, bool, int]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        td = Path(env["TMPDIR"])
        existed = td.is_dir()
        if existed:
            (td / "scratch.txt").write_text("temp\n", encoding="utf-8")
        git_rc = _git_toplevel(td).returncode
        seen.append((td, existed, git_rc))
        return ExecResult(returncode=0, stdout="", stderr="")

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"a": {"type": "exec", "cmd": "true"}, "b": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "a"}, {"use": "b"}]},
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=repo / ".dopflow" / "runs",
        tasks=_Tasks(),
        workspace=FakeWorkspaceProvider(repo),
        exec_runner=exec_runner,
    )
    result = asyncio.run(engine.run(only_task="TASK-7"))
    assert result.ok, result.error
    assert len(seen) == 2
    assert seen[0][0] != seen[1][0]
    assert all(existed for _, existed, _ in seen)
    assert all(rc != 0 for _, _, rc in seen)
    repo_resolved = repo.resolve()
    assert all(not td.resolve().is_relative_to(repo_resolved) for td, _, _ in seen)
    assert all(not td.exists() for td, _, _ in seen)
    assert not (repo / ".dopflow" / "runs" / result.run_id / "tmp").exists()


def test_exec_node_cleans_up_tmpdir_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_os_tempdir(monkeypatch)
    seen: list[Path] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        td = Path(env["TMPDIR"])
        (td / "leftover.txt").write_text("boom\n", encoding="utf-8")
        seen.append(td)
        return ExecResult(returncode=1, stdout="", stderr="failed")

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"a": {"type": "exec", "cmd": "false"}},
            "flows": {"build": [{"use": "a"}]},
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_Tasks(),
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
    )
    result = asyncio.run(engine.run(only_task="TASK-7"))
    assert not result.ok
    assert len(seen) == 1
    assert not seen[0].exists()


def test_a_nodes_own_tmpdir_wins() -> None:
    kw: dict[str, Any] = {"base": {"TMPDIR": "/op"}, "prefix": "/usr", "base_prefix": "/usr", "dop_bin": "/d"}
    assert lane_environment({"TMPDIR": "/node"}, **kw)["TMPDIR"] == "/node"
    assert lane_environment({}, **kw)["TMPDIR"] == "/op"


def test_each_agent_session_gets_its_own_tmpdir_outside_repo_and_cleans_it_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_engine_and_cli import FakeHarness

    _use_os_tempdir(monkeypatch)
    repo = _init_git_repo(tmp_path / "repo")
    seen: list[tuple[Path, bool, int]] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        td = Path(req.env["TMPDIR"])
        existed = td.is_dir()
        if existed:
            (td / "scratch.txt").write_text("temp\n", encoding="utf-8")
        git_rc = _git_toplevel(td).returncode
        seen.append((td, existed, git_rc))
        return SessionResult(ok=True, session_id=f"s{len(seen)}", text="done")

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"a": {"type": "agent", "prompt": "one"}, "b": {"type": "agent", "prompt": "two"}},
            "flows": {"build": [{"use": "a"}, {"use": "b"}]},
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=repo / ".dopflow" / "runs",
        tasks=_Tasks(),
        workspace=FakeWorkspaceProvider(repo),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=ok_exec,
    )
    result = asyncio.run(engine.run(only_task="TASK-7"))
    assert result.ok, result.error
    assert len(seen) == 2
    assert seen[0][0] != seen[1][0]
    assert all(existed for _, existed, _ in seen)
    assert all(rc != 0 for _, _, rc in seen)
    repo_resolved = repo.resolve()
    assert all(not td.resolve().is_relative_to(repo_resolved) for td, _, _ in seen)
    assert all(not td.exists() for td, _, _ in seen)
    assert not (repo / ".dopflow" / "runs" / result.run_id / "tmp").exists()


def test_workspace_env_is_merged_into_exec_and_agent_nodes(tmp_path: Path) -> None:
    from test_engine_and_cli import FakeHarness

    class _EnvWorkspace(FakeWorkspaceProvider):
        def acquire(self, lane: str, base_ref: str) -> Workspace:
            ws = super().acquire(lane, base_ref)
            return ws.model_copy(update={"env": {"WORKSPACE_FLAG": "enabled", "TMPDIR": "/must-not-win"}})

    exec_envs: list[dict[str, str]] = []
    agent_envs: list[dict[str, str]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        exec_envs.append(dict(env))
        return ExecResult(returncode=0, stdout="", stderr="")

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        agent_envs.append(dict(req.env))
        return SessionResult(ok=True, session_id="s1", text="done")

    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "step_exec": {"type": "exec", "cmd": "true"},
                "step_agent": {"type": "agent", "prompt": "hi"},
            },
            "flows": {"build": [{"use": "step_exec"}, {"use": "step_agent"}]},
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=_Tasks(),
        workspace=_EnvWorkspace(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=exec_runner,
    )
    result = asyncio.run(engine.run(only_task="TASK-7"))
    assert result.ok, result.error
    assert len(exec_envs) == 1
    assert exec_envs[0]["WORKSPACE_FLAG"] == "enabled"
    assert exec_envs[0]["TMPDIR"] != "/must-not-win"
    assert len(agent_envs) == 1
    assert agent_envs[0]["WORKSPACE_FLAG"] == "enabled"
    assert agent_envs[0]["TMPDIR"] != "/must-not-win"
