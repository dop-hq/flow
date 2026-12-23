"""Task and workspace providers load through their entry-point groups, and missing providers stop
`dop run` before the first node naming the extra to install."""

from __future__ import annotations

import ast
import subprocess
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

import dopflow.cli
from dopflow import plugins
from dopflow.cli import app
from dopflow.plugins import (
    available_task_providers,
    available_workspace_providers,
    build_task_provider,
    build_workspace_provider,
    workspace_provider_name,
)
from dopflow.protocols import CONTRACT_VERSION
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

WF = (
    "version: 1\nname: t\nentry: build\ntasks:\n  provider: {provider}\n"
    "modules:\n  hello:\n    type: exec\n    cmd: echo\nflows:\n  build:\n    - use: hello\n"
)


def _wf(tasks: dict[str, Any]) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "w",
            "entry": "build",
            "tasks": tasks,
            "modules": {"m": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "m"}]},
        }
    )


def test_cli_imports_no_provider_or_workspace_module() -> None:
    tree = ast.parse(Path(dopflow.cli.__file__).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
    banned = (
        "dopflow.providers",
        "dopflow.workspaces",
        "dopflow_yaml",
        "dopflow_backlog_md",
        "dopflow_git_worktree",
        "dopflow_dir",
    )
    assert [m for m in imported if m.startswith(banned)] == []


def test_built_in_providers_are_installed() -> None:
    assert {"yaml", "backlog-md"} <= set(available_task_providers())
    assert {"git-worktree", "dir"} <= set(available_workspace_providers())


def test_unknown_task_provider_fails_validate_with_installed_list(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(WF.format(provider="jira"), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "unknown task provider 'jira'" in res.output
    assert f"installed: {', '.join(available_task_providers())}" in res.output


def test_known_task_provider_passes_validate(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(WF.format(provider="yaml"), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output


class _ForeignProvider:
    name = "foreign"
    contract_version = CONTRACT_VERSION
    capabilities: ClassVar[set[str]] = set()

    def __init__(self, wf: WorkflowSpec, repo: Path) -> None:
        self.wf = wf
        self.repo = repo

    @classmethod
    def from_workflow(
        cls, wf: WorkflowSpec, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> _ForeignProvider:
        return cls(wf, repo)


class _ForeignWorkspace(FakeWorkspaceProvider):
    @classmethod
    def from_repo(cls, repo: Path) -> _ForeignWorkspace:
        return cls(repo)


def test_task_provider_from_another_package_is_built_through_its_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = plugins.entry_points

    def fake(*, group: str) -> list[EntryPoint]:
        eps = list(real(group=group))
        if group == plugins.TASK_PROVIDER_GROUP:
            eps.append(EntryPoint(name="foreign", value=f"{__name__}:_ForeignProvider", group=group))
        return eps

    monkeypatch.setattr(plugins, "entry_points", fake)
    wf = _wf({"provider": "foreign"})
    provider = build_task_provider(
        wf, workflow_path=tmp_path / "workflow.yaml", tasks_path=None, repo=tmp_path
    )
    assert isinstance(provider, _ForeignProvider)
    assert provider.wf is wf and provider.repo == tmp_path


def test_workspace_choice_selects_git_worktree_in_git_repo_and_dir_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert workspace_provider_name(plain) == "dir"

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert workspace_provider_name(repo) == "git-worktree"

    def fake(*, group: str) -> list[EntryPoint]:
        if group == plugins.WORKSPACE_PROVIDER_GROUP:
            return [
                EntryPoint(name="dir", value=f"{__name__}:_ForeignWorkspace", group=group),
                EntryPoint(name="git-worktree", value=f"{__name__}:_ForeignWorkspace", group=group),
            ]
        return []

    monkeypatch.setattr(plugins, "entry_points", fake)
    assert isinstance(build_workspace_provider(plain), _ForeignWorkspace)
    assert isinstance(build_workspace_provider(repo), _ForeignWorkspace)


def test_dop_run_stops_before_first_node_and_names_extra_when_task_provider_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #3: a workflow whose task provider is not installed stops before the first node and names
    the extra to install."""
    real = plugins.entry_points

    def without_backlog(*, group: str) -> list[EntryPoint]:
        eps = list(real(group=group))
        if group == plugins.TASK_PROVIDER_GROUP:
            return [ep for ep in eps if ep.name != "backlog-md"]
        return eps

    monkeypatch.setattr(plugins, "entry_points", without_backlog)
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\ntasks:\n  provider: backlog-md\n"
        "modules:\n  first:\n    type: exec\n    cmd: touch first-node-ran\n"
        "flows:\n  build:\n    - use: first\n",
        encoding="utf-8",
    )
    runs_dir = tmp_path / "runs"
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--only", "T-1", "--repo", str(tmp_path), "--runs-dir", str(runs_dir)],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 1, res.output
    assert "run setup failed" in res.output
    assert "backlog-md" in res.output
    assert "dopflow[backlog-md]" in res.output
    assert not (tmp_path / "first-node-ran").exists()
    assert not list(runs_dir.glob("*/events.jsonl"))


def test_dop_run_in_git_repo_without_git_worktree_stops_before_first_node_and_names_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC #5: inside a git repository without git-worktree installed, dop run stops before the first
    node and names the extra; it never falls back to dir."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    real = plugins.entry_points

    def without_git_worktree(*, group: str) -> list[EntryPoint]:
        eps = list(real(group=group))
        if group == plugins.WORKSPACE_PROVIDER_GROUP:
            return [ep for ep in eps if ep.name != "git-worktree"]
        return eps

    monkeypatch.setattr(plugins, "entry_points", without_git_worktree)
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\ntasks:\n  provider: yaml\n"
        "modules:\n  first:\n    type: exec\n    cmd: touch first-node-ran\n"
        "flows:\n  build:\n    - use: first\n",
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text("tasks:\n  - id: T-1\n    title: T-1\n    status: ready\n", encoding="utf-8")
    runs_dir = tmp_path / "runs"
    res = CliRunner().invoke(
        app,
        [
            "run",
            str(wf),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(repo),
            "--runs-dir",
            str(runs_dir),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 1, res.output
    assert "run setup failed" in res.output
    assert "git-worktree" in res.output
    assert "dopflow[git-worktree]" in res.output
    assert not (repo / "first-node-ran").exists()
    assert not list(runs_dir.glob("*/events.jsonl"))


def _init_committed_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    sub = repo / "src" / "pkg"
    sub.mkdir(parents=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    (sub / "mod.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return sub


def _write_touch_workflow(folder: Path) -> tuple[Path, Path]:
    wf = folder / "workflow.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\ntasks:\n  provider: yaml\n"
        "modules:\n  first:\n    type: exec\n    cmd: touch first-node-ran\n"
        "flows:\n  build:\n    - use: first\n",
        encoding="utf-8",
    )
    tasks_file = folder / "tasks.yaml"
    tasks_file.write_text("tasks:\n  - id: T-1\n    title: T-1\n    status: ready\n", encoding="utf-8")
    return wf, tasks_file


def test_workspace_choice_selects_git_worktree_in_subdirectory_and_refuses_bare(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sub = _init_committed_repo(repo)
    assert workspace_provider_name(sub) == "git-worktree"
    provider = build_workspace_provider(sub)
    assert provider.name == "git-worktree"
    assert provider.repo == repo.resolve()  # type: ignore[attr-defined]

    plain = tmp_path / "plain"
    plain.mkdir()
    assert workspace_provider_name(plain) == "dir"

    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    with pytest.raises(ValueError, match="bare"):
        workspace_provider_name(bare)
    with pytest.raises(ValueError, match="bare"):
        build_workspace_provider(bare)


def test_dop_run_from_subdirectory_uses_git_worktree_and_leaves_checkout_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    sub = _init_committed_repo(repo)
    wf, tasks_file = _write_touch_workflow(tmp_path)
    runs_dir = tmp_path / "runs"

    monkeypatch.chdir(sub)
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--only", "T-1", "--tasks", str(tasks_file), "--runs-dir", str(runs_dir)],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert not (repo / "first-node-ran").exists()
    assert not (sub / "first-node-ran").exists()
    worktrees = list((repo / ".dopflow" / "worktrees").iterdir())
    assert len(worktrees) == 1
    assert (worktrees[0] / "first-node-ran").exists()
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True
    )
    assert status.stdout.strip() == ""


def test_dop_run_with_repo_subdirectory_uses_git_worktree_and_leaves_checkout_untouched(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    sub = _init_committed_repo(repo)
    wf, tasks_file = _write_touch_workflow(tmp_path)
    runs_dir = tmp_path / "runs"

    res = CliRunner().invoke(
        app,
        [
            "run",
            str(wf),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(sub),
            "--runs-dir",
            str(runs_dir),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert not (repo / "first-node-ran").exists()
    assert not (sub / "first-node-ran").exists()
    worktrees = list((repo / ".dopflow" / "worktrees").iterdir())
    assert len(worktrees) == 1
    assert (worktrees[0] / "first-node-ran").exists()
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], check=True, capture_output=True, text=True
    )
    assert status.stdout.strip() == ""


def test_dop_run_outside_git_repo_uses_dir_provider(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    wf, tasks_file = _write_touch_workflow(tmp_path)
    runs_dir = tmp_path / "runs"

    res = CliRunner().invoke(
        app,
        [
            "run",
            str(wf),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(plain),
            "--runs-dir",
            str(runs_dir),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert (plain / "first-node-ran").exists()


def test_dop_run_in_bare_repo_is_refused_with_clear_message(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    wf, tasks_file = _write_touch_workflow(tmp_path)
    runs_dir = tmp_path / "runs"

    res = CliRunner().invoke(
        app,
        [
            "run",
            str(wf),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(bare),
            "--runs-dir",
            str(runs_dir),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 1, res.output
    assert "run setup failed" in res.output
    assert "bare" in res.output.lower()
    assert not (bare / "first-node-ran").exists()

    # Without --runs-dir, the refusal still reports run setup failed rather than policy invalid.
    res_no_runs = CliRunner().invoke(
        app,
        ["run", str(wf), "--only", "T-1", "--tasks", str(tasks_file), "--repo", str(bare)],
        env={"COLUMNS": "300"},
    )
    assert res_no_runs.exit_code == 1, res_no_runs.output
    assert "run setup failed" in res_no_runs.output
    assert "bare" in res_no_runs.output.lower()
