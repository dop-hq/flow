"""Where an edge's `call` or `goto` leads: back to the failed step or to `then`, and which failures
of a `park: true` edge fail the run instead of parking it."""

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


def _run_gate(tmp_path: Path, on_fail: dict[str, Any], codes: dict[str, list[int]]) -> tuple[Any, list[str]]:
    """Run `gate` (with `on_fail`) then `next`; `codes` holds each command's exit codes, then 0."""
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        queue = codes.get(cmd, [])
        return ExecResult(queue.pop(0) if queue else 0)

    wf = WorkflowSpec.model_validate(
        {
            "name": "park",
            "modules": {name: {"type": "exec", "cmd": name} for name in ("gate", "repair", "clean", "next")},
            "flows": {"build": [{"use": "gate", "on_fail": on_fail}, {"use": "next"}]},
        }
    )
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner)
    return asyncio.run(engine.run(only_task="TASK-1")), calls


def test_a_call_edge_without_then_runs_the_failed_step_again(tmp_path: Path) -> None:
    outcome, calls = _run_gate(tmp_path, {"call": "repair", "max": 2, "park": True}, {"gate": [1]})

    assert outcome.ok
    assert calls == ["gate", "repair", "gate", "next"]


@pytest.mark.parametrize(
    ("edge", "expected_calls"),
    [
        ({"when": "'x' == 'y'"}, ["gate"]),
        ({"then": "clean"}, ["gate", "repair", "clean"]),
    ],
    ids=["when-does-not-hold", "then-module-fails"],
)
def test_a_park_edge_fails_the_run_without_parking(
    tmp_path: Path, edge: dict[str, Any], expected_calls: list[str]
) -> None:
    on_fail = {"call": "repair", "max": 2, "park": True, **edge}
    outcome, calls = _run_gate(tmp_path, on_fail, {"gate": [1], "clean": [1]})

    assert not outcome.ok and not outcome.parked
    assert calls == expected_calls
