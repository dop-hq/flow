"""A `then` module that fails after an edge's `call` or `goto` fails the run."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


@pytest.mark.parametrize(
    ("on_fail", "expected_calls"),
    [
        ({"call": "fix", "then": "after", "max": 1}, ["gate", "fix", "after"]),
        ({"goto": "repair", "then": "after", "max": 1}, ["fix", "gate", "fix", "after"]),
    ],
    ids=["call", "goto"],
)
def test_a_failed_then_module_of_an_edge_fails_the_run(
    tmp_path: Path, on_fail: dict[str, Any], expected_calls: list[str]
) -> None:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        failing = cmd == "after" or (cmd == "gate" and calls.count("gate") == 1)
        return ExecResult(1 if failing else 0, stderr=f"{cmd} broke" if failing else "")

    steps: list[dict[str, Any]] = [{"use": "gate", "on_fail": on_fail}, {"use": "next"}]
    if "goto" in on_fail:
        steps.insert(0, {"id": "repair", "use": "fix"})  # the step `goto` jumps back to
    wf = WorkflowSpec.model_validate(
        {
            "name": "then",
            "modules": {name: {"type": "exec", "cmd": name} for name in ("gate", "fix", "after", "next")},
            "flows": {"build": steps},
        }
    )
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert not outcome.ok
    assert "after broke" in (outcome.error or "")
    assert calls == expected_calls  # the step after the edge's one never runs
