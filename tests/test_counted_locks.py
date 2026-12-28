"""Counted locks: `policy.yaml` `locks:` bounds how many lanes hold a named lock at once."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner
from waits import queued, until

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, build_plan
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

ACCOUNTS = {"seat": {"harness": "claude"}}


def _policy(locks: dict[str, Any] | None = None) -> PolicySpec:
    data: dict[str, Any] = {"accounts": ACCOUNTS, "routes": {"task": ["seat"]}}
    if locks is not None:
        data["locks"] = locks
    return PolicySpec.model_validate(data)


def _tasks(path: Path, *ids: str) -> FakeTaskProvider:
    items = [{"id": tid, "title": tid, "status": "ready"} for tid in ids]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


# ------------------------------------------------------------------ schema


def test_policy_locks_defaults_empty_and_accepts_positive_counts() -> None:
    assert _policy().locks == {}
    pol = _policy({"tests": 2, "base": 1})
    assert pol.locks == {"tests": 2, "base": 1}


@pytest.mark.parametrize(
    "bad_locks",
    [
        {"tests": 0},
        {"tests": -1},
        {"tests": True},
        {"tests": "2"},
        {"tests": 1.5},
        {"": 2},
        {"   ": 1},
    ],
)
def test_policy_locks_rejects_invalid_names_and_counts(bad_locks: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _policy(bad_locks)


# ------------------------------------------------------------------ engine semaphores


@pytest.mark.parametrize(
    ("locks", "module_lock", "step_lock", "expected_peak"),
    [
        pytest.param({"tests": 2}, "tests", None, 2, id="configured-count-2"),
        pytest.param({"tests": 2}, "base", None, 1, id="unlisted-lock-counts-1"),
        pytest.param({"tests": 2}, "base", "tests", 2, id="step-lock-wins-over-module"),
        pytest.param({}, "tests", None, 1, id="empty-policy-locks-counts-1"),
    ],
)
def test_counted_lock_bounds_concurrent_nodes_across_lanes(
    tmp_path: Path,
    locks: dict[str, int],
    module_lock: str | None,
    step_lock: str | None,
    expected_peak: int,
) -> None:
    state = {"active": 0, "peak": 0, "ran": []}

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        # every lane stands at the lock before one leaves it, so a lock that admits more shows
        await until(
            lambda: state["active"] + len(state["ran"]) + sum(map(queued, engine._locks.values())) >= 4,
            "all four lanes at the lock",
        )
        state["active"] -= 1
        state["ran"].append(env["DOP_LANE"])
        return ExecResult(0)

    test_mod: dict[str, Any] = {"type": "exec", "cmd": "pytest"}
    if module_lock:
        test_mod["lock"] = module_lock
    step: dict[str, Any] = {"use": "test", **({"lock": step_lock} if step_lock else {})}
    wf = WorkflowSpec.model_validate(
        {
            "name": "counted-lock-demo",
            "tasks": {"provider": "yaml"},
            "scheduler": {"concurrency": 4},
            "modules": {"test": test_mod},
            "flows": {"build": [step]},
        }
    )
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2", "T-3", "T-4")
    pol = _policy(locks)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(pol),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks).run())
    assert outcome.ok
    assert sorted(state["ran"]) == ["lane-T-1", "lane-T-2", "lane-T-3", "lane-T-4"]
    assert state["peak"] == expected_peak


def test_different_modules_sharing_a_lock_share_its_semaphore(tmp_path: Path) -> None:
    state = {"active": 0, "peak": 0, "calls": 0}

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await until(lambda: state["peak"] >= 2, "two commands holding the lock")
        state["active"] -= 1
        state["calls"] += 1
        return ExecResult(0)

    wf = WorkflowSpec.model_validate(
        {
            "name": "shared-lock",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land", "concurrency": 4},
            "modules": {
                "lane-gate": {"type": "exec", "lock": "tests", "cmd": "pytest lane"},
                "base-gate": {"type": "exec", "lock": "tests", "cmd": "pytest base"},
            },
            "flows": {
                "build": [{"use": "lane-gate"}],
                "land": [{"use": "base-gate"}],
            },
        }
    )
    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2", "T-3", "T-4")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
        locks={"tests": 2},
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks).run())
    assert outcome.ok
    assert state["calls"] == 8
    assert state["peak"] == 2


def test_engine_rejects_non_positive_lock_count(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "bad-lock",
            "modules": {"m": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "m"}]},
        }
    )
    with pytest.raises(ValueError, match="locks"):
        StepEngine(wf, runs_dir=tmp_path / "runs", locks={"tests": 0})


# ------------------------------------------------------------------ dop plan


def _plan_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "lock-plan",
            "tasks": {"provider": "yaml"},
            "scheduler": {"land": "land"},
            "modules": {
                "work": {"type": "exec", "cmd": "echo work"},
                "gate": {"type": "exec", "lock": "tests", "cmd": "pytest"},
                "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "git merge"},
            },
            "flows": {
                "build": [
                    {"use": "work"},
                    {"use": "gate"},
                    {"id": "fast-gate", "use": "gate", "lock": "base"},
                ],
                "land": [{"use": "merge"}],
            },
        }
    )


def test_build_plan_reports_each_nodes_lock_and_count() -> None:
    wf = _plan_workflow()
    pol = _policy({"tests": 2})

    with_policy = {s.step_id: (s.lock, s.lock_count) for s in build_plan(wf, router=PolicyRouter(pol)).steps}
    assert with_policy == {
        "work": (None, None),
        "gate": ("tests", 2),
        "fast-gate": ("base", 1),
        "merge": ("base", 1),
    }

    without_policy = {s.step_id: (s.lock, s.lock_count) for s in build_plan(wf).steps}
    assert without_policy == {
        "work": (None, None),
        "gate": ("tests", 1),
        "fast-gate": ("base", 1),
        "merge": ("base", 1),
    }


def test_dop_plan_cli_shows_lock_and_count(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "name": "lock-plan-cli",
                "tasks": {"provider": "yaml"},
                "scheduler": {"land": "land"},
                "modules": {
                    "work": {"type": "exec", "cmd": "echo work"},
                    "gate": {"type": "exec", "lock": "tests", "cmd": "pytest"},
                    "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "git merge"},
                },
                "flows": {
                    "build": [{"use": "work"}, {"use": "gate"}],
                    "land": [{"use": "merge"}],
                },
            }
        ),
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, "T-1")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(
        yaml.safe_dump({"accounts": ACCOUNTS, "routes": {"task": ["seat"]}, "locks": {"tests": 2}}),
        encoding="utf-8",
    )

    res = CliRunner().invoke(
        app,
        [
            "plan",
            str(wf_file),
            "--policy",
            str(pol_file),
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert "Lock" in res.output
    assert "tests (2)" in res.output
    assert "base (1)" in res.output

    no_pol = CliRunner().invoke(
        app,
        [
            "plan",
            str(wf_file),
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
            "--harness",
            "claude",
        ],
        env={"COLUMNS": "300"},
    )
    assert no_pol.exit_code == 0, no_pol.output
    assert "tests (1)" in no_pol.output
    assert "base (1)" in no_pol.output
