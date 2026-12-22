"""The dopflow-backlog-md distribution registers its provider in `dopflow.task_providers`."""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.plugins import build_task_provider
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow_backlog_md.provider import BacklogMdProvider

BASE = "version: 1\nname: t\nentry: b\nmodules: {m: {type: exec, cmd: 'true'}}\nflows: {b: [{use: m}]}\n"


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


def _board(root: Path) -> Path:
    (root / ".backlog" / "tasks").mkdir(parents=True)
    return root


def _validate(tmp_path: Path, tasks: str) -> tuple[int, str]:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(f"tasks: {tasks}\n{BASE}", encoding="utf-8")
    result = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "300"})
    return result.exit_code, " ".join(result.output.split())


def test_the_distribution_registers_the_backlog_md_task_provider() -> None:
    [ep] = [ep for ep in entry_points(group="dopflow.task_providers") if ep.name == "backlog-md"]
    assert ep.dist is not None and ep.dist.name == "dopflow-backlog-md"
    assert ep.load() is BacklogMdProvider


def test_backlog_md_provider_builds_from_the_repo_board(tmp_path: Path) -> None:
    _board(tmp_path)
    provider = build_task_provider(
        _wf({"provider": "backlog-md", "options": {"check_criteria": False}}),
        workflow_path=tmp_path / "wf" / "workflow.yaml",
        tasks_path=None,
        repo=tmp_path,
    )
    assert isinstance(provider, BacklogMdProvider)
    assert provider.root == tmp_path.resolve()
    assert "can_check_criteria" not in provider.capabilities


def test_tasks_board_resolves_relative_to_workflow_file(tmp_path: Path) -> None:
    board = _board(tmp_path / "elsewhere")
    wf_dir = tmp_path / "wf"
    wf_dir.mkdir()
    provider = build_task_provider(
        _wf({"provider": "backlog-md", "options": {"board": "../elsewhere"}}),
        workflow_path=wf_dir / "workflow.yaml",
        tasks_path=None,
        repo=tmp_path / "repo",
    )
    assert isinstance(provider, BacklogMdProvider)
    assert provider.root == board.resolve()


def test_cli_tasks_path_overrides_tasks_board(tmp_path: Path) -> None:
    _board(tmp_path / "configured")
    override = _board(tmp_path / "override")
    provider = build_task_provider(
        _wf({"provider": "backlog-md", "options": {"board": str(tmp_path / "configured")}}),
        workflow_path=tmp_path / "workflow.yaml",
        tasks_path=override,
        repo=tmp_path,
    )
    assert isinstance(provider, BacklogMdProvider)
    assert provider.root == override.resolve()


def test_missing_configured_board_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        build_task_provider(
            _wf({"provider": "backlog-md", "options": {"board": str(tmp_path / "nope")}}),
            workflow_path=tmp_path / "workflow.yaml",
            tasks_path=None,
            repo=tmp_path,
        )


def test_valid_backlog_md_options_pass_and_reach_the_provider(tmp_path: Path) -> None:
    code, out = _validate(
        tmp_path,
        "{provider: backlog-md, blocked_label: blocked, "
        "options: {board: ., status_map: {blocked: Blocked}, check_criteria: false}}",
    )
    assert code == 0, out

    _board(tmp_path / "elsewhere")
    wf = tmp_path / "wf" / "workflow.yaml"
    wf.parent.mkdir()
    wf.write_text(
        "tasks: {provider: backlog-md, blocked_label: waiting, options: "
        "{board: ../elsewhere, status_map: {in_review: Review}, check_criteria: false}}\n" + BASE,
        encoding="utf-8",
    )
    provider = build_task_provider(load_workflow(wf), workflow_path=wf, tasks_path=None, repo=tmp_path / "repo")
    assert isinstance(provider, BacklogMdProvider)
    assert provider.root == (tmp_path / "elsewhere").resolve()
    assert provider.status_map["in_review"] == "Review"
    assert provider.blocked_label == "waiting"
    assert "can_check_criteria" not in provider.capabilities


@pytest.mark.parametrize(
    ("tasks", "path"),
    [
        ("{provider: backlog-md, options: {bord: .}}", "tasks.options.bord"),
        ("{provider: backlog-md, options: {check_criteria: maybe}}", "tasks.options.check_criteria"),
        ("{provider: backlog-md, options: {commit: maybe}}", "tasks.options.commit"),
        ("{provider: backlog-md, options: {status_map: {finished: Done}}}", "tasks.options.status_map.finished"),
    ],
)
def test_validate_reports_a_bad_backlog_md_option_with_its_path(tmp_path: Path, tasks: str, path: str) -> None:
    code, out = _validate(tmp_path, tasks)
    assert code == 1, out
    assert "workflow invalid" in out
    assert path in out
    assert "backlog-md" in out


def test_from_workflow_accepts_commit_wave(tmp_path: Path) -> None:
    (tmp_path / ".backlog" / "tasks").mkdir(parents=True)
    wf_path = tmp_path / "wf.yaml"
    wf_path.write_text(
        "version: 1\nname: demo\nentry: main\n"
        "tasks:\n  provider: backlog-md\n  options:\n    board: .\n    commit: wave\n"
        "modules:\n  a: {type: exec, cmd: 'true'}\nflows:\n  main: [{use: a}]\n",
        encoding="utf-8",
    )
    provider = build_task_provider(load_workflow(wf_path), workflow_path=wf_path, tasks_path=None, repo=tmp_path)
    assert isinstance(provider, BacklogMdProvider)
    assert provider.commit == "wave"


@pytest.mark.parametrize("key", ["board", "status_map", "check_criteria", "commit"])
def test_a_backlog_md_option_outside_tasks_options_names_where_it_goes(tmp_path: Path, key: str) -> None:
    value = {"board": ".", "status_map": "{}", "check_criteria": "false", "commit": "true"}[key]
    code, out = _validate(tmp_path, f"{{provider: backlog-md, {key}: {value}}}")
    assert code == 1, out
    assert f"tasks.options.{key}" in out


def test_status_map_board_status_named_by_two_entries_fails_validate(tmp_path: Path) -> None:
    code, out = _validate(
        tmp_path,
        "{provider: backlog-md, options: {status_map: {done: [Done, Review], in_review: Review}}}",
    )
    assert code != 0
    assert "status_map.done" in out and "status_map.in_review" in out


def test_status_map_empty_list_fails_validate(tmp_path: Path) -> None:
    code, out = _validate(tmp_path, "{provider: backlog-md, options: {status_map: {done: []}}}")
    assert code != 0
    assert "status_map.done" in out
