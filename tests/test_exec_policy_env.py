"""Exec nodes receive `DOP_POLICY` with the absolute path of the active policy file."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


class _FakeTasks:
    name = "fake"

    def list_ready(self, **kwargs: Any) -> list[Task]:
        return [Task(id="TASK-1", title="t", description="d", tier="standard")]

    def get_task(self, task_id: str) -> Task:
        return Task(id=task_id, title="t", description="d", tier="standard")

    def set_status(self, task_id: str, status: str, **kwargs: Any) -> None:
        pass

    def add_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def remove_labels(self, task_id: str, labels: list[str]) -> None:
        pass

    def add_comment(self, task_id: str, body: str) -> None:
        pass


def _workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "policy-env",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {"gate": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "gate"}]},
        }
    )


def _run_with_policy(tmp_path: Path, policy_path: Path | None) -> dict[str, str]:
    seen: list[dict[str, str]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        seen.append(dict(env))
        return ExecResult(0)

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        tasks=_FakeTasks(),
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        policy_path=policy_path,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert len(seen) == 1
    return seen[0]


def test_exec_node_receives_absolute_dop_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "custom-policy.yaml"
    policy.write_text("accounts: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    env = _run_with_policy(tmp_path, Path("custom-policy.yaml"))
    assert env["DOP_POLICY"] == str(policy.resolve())


def test_exec_node_omits_dop_policy_when_no_policy_is_in_force(tmp_path: Path) -> None:
    env = _run_with_policy(tmp_path, None)
    assert "DOP_POLICY" not in env
