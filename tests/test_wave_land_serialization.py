"""Unit `scheduler.land` serialization per target branch in a wave."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from waits import BOUND_S, queued, until

from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.engine.run_state import UnitLink, WaveInfo
from dopflow.plugins import build_workspace_provider
from dopflow.protocols import Workspace
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

pytestmark = pytest.mark.usefixtures("pool_order")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=dict(os.environ)
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "dop@example.invalid")
    _git(repo, "config", "user.name", "dop")
    (repo / "README").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _tasks(path: Path, *ids: str) -> FakeTaskProvider:
    items = [{"id": tid, "title": tid, "status": "ready"} for tid in ids]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _wave_workflow(*, gate_extra: dict[str, Any] | None = None, concurrency: int = 2) -> WorkflowSpec:
    gate: dict[str, Any] = {"type": "exec", "cmd": "gate", **(gate_extra or {})}
    return WorkflowSpec.model_validate(
        {
            "name": "land-serial-demo",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {
                "provider": "yaml",
                "transitions": {
                    "landed": {"to": "done"},
                    "failure": {"to": "blocked"},
                    "parked": {"to": "blocked"},
                },
            },
            "modules": {
                "impl": {"type": "exec", "cmd": "impl {{task.id}}"},
                "rebase": {"type": "exec", "cmd": "rebase"},
                "gate": gate,
                "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "merge"},
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "concurrency": concurrency, "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "impl"}],
                "land": [{"use": "rebase"}, {"use": "gate"}, {"use": "merge"}],
            },
        }
    )


def test_parallel_units_serialize_land_on_same_wave_branch_without_ff_failure(tmp_path: Path) -> None:
    """Two parallel units landing onto the same wave branch run their build flow concurrently,
    never overlap in `scheduler.land`, and both fast-forward merge without retrying."""
    repo = _repo(tmp_path)
    wf = WorkflowSpec.model_validate(
        {
            "name": "wave-serial-git",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {
                "provider": "yaml",
                "transitions": {"landed": {"to": "done"}, "failure": {"to": "blocked"}},
            },
            "modules": {
                "impl": {
                    "type": "exec",
                    "cmd": "echo {{task.id}} > {{task.id}}.txt && git add -A && git commit -qm {{task.id}}",
                },
                "rebase": {"type": "exec", "cmd": "git rebase {{base.ref}}"},
                "gate": {"type": "exec", "cmd": "true"},
                "merge": {
                    "type": "exec",
                    "access": "base-write",
                    "lock": "base",
                    "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
                },
            },
            "flows": {
                "build": [{"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"}],
                "unit": [{"use": "impl"}],
                "land": [{"use": "rebase"}, {"use": "gate"}, {"use": "merge"}],
            },
        }
    )

    build_active = 0
    build_peak = 0
    land_active = 0
    land_peak = 0
    unit_land_trace: list[tuple[str, str]] = []
    in_land: set[str] = set()
    landed: set[str] = set()

    async def tracked_exec(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        nonlocal build_active, build_peak, land_active, land_peak
        task_id = env.get("DOP_TASK_ID", "")
        is_unit = task_id in {"T-1", "T-2"}
        if is_unit and "git commit" in cmd:
            build_active += 1
            build_peak = max(build_peak, build_active)
            try:
                await until(lambda: build_peak >= 2, "both units building")
                return await default_exec_runner(cmd, cwd, env, **kwargs)
            finally:
                build_active -= 1
        if is_unit and cmd.startswith("git rebase"):
            in_land.add(task_id)
            land_active = len(in_land)
            land_peak = max(land_peak, land_active)
            unit_land_trace.append((task_id, "rebase"))
            return await default_exec_runner(cmd, cwd, env, **kwargs)
        if is_unit and cmd == "true":
            unit_land_trace.append((task_id, "gate"))
            # Hold inside gate until the other unit stands at the land lock: without the lock both
            # would rebase onto the same wave head and race on merge.
            await until(
                lambda: len(landed | in_land) + sum(map(queued, engine._land_locks.values())) >= 2,
                "the other unit at the land flow",
            )
            return await default_exec_runner(cmd, cwd, env, **kwargs)
        if is_unit and "merge -q --ff-only" in cmd:
            unit_land_trace.append((task_id, "merge"))
            try:
                return await default_exec_runner(cmd, cwd, env, **kwargs)
            finally:
                in_land.discard(task_id)
                landed.add(task_id)
        return await default_exec_runner(cmd, cwd, env, **kwargs)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=build_workspace_provider(repo),
        exec_runner=tracked_exec,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(u.unit_id for u in outcome.units if u.landed) == ["T-1", "T-2"]
    assert build_peak == 2
    assert land_peak == 1
    assert len(unit_land_trace) == 6
    first_unit = unit_land_trace[0][0]
    second_unit = unit_land_trace[3][0]
    assert first_unit != second_unit
    assert unit_land_trace[:3] == [(first_unit, "rebase"), (first_unit, "gate"), (first_unit, "merge")]
    assert unit_land_trace[3:] == [(second_unit, "rebase"), (second_unit, "gate"), (second_unit, "merge")]
    assert sorted(p.name for p in repo.iterdir() if p.suffix == ".txt") == ["T-1.txt", "T-2.txt"]


def test_other_unit_builds_in_parallel_while_first_unit_lands(tmp_path: Path) -> None:
    """While one unit holds the land lock, another unit continues its build flow in parallel."""
    wf = _wave_workflow(concurrency=2)
    t1_in_land = asyncio.Event()
    t2_built = asyncio.Event()
    land_active = 0
    land_peak = 0

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        nonlocal land_active, land_peak
        task_id = env.get("DOP_TASK_ID", "")
        if cmd == "impl T-2":
            await asyncio.wait_for(t1_in_land.wait(), timeout=BOUND_S)
            t2_built.set()
            return ExecResult(0)
        if cmd == "rebase" and task_id in {"T-1", "T-2"}:
            land_active += 1
            land_peak = max(land_peak, land_active)
            return ExecResult(0)
        if cmd == "gate" and task_id == "T-1":
            t1_in_land.set()
            await asyncio.wait_for(t2_built.wait(), timeout=BOUND_S)
            return ExecResult(0)
        if cmd == "merge" and task_id in {"T-1", "T-2"}:
            land_active -= 1
            return ExecResult(0)
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(engine.run_wave())
    assert outcome.ok and outcome.landed, outcome.error
    assert sorted(u.unit_id for u in outcome.units if u.landed) == ["T-1", "T-2"]
    assert land_peak == 1
    assert t2_built.is_set()


def test_land_lock_released_on_failure(tmp_path: Path) -> None:
    """A unit whose `scheduler.land` fails releases the land lock so waiting units land."""
    wf = _wave_workflow(concurrency=2)
    t1_in_land = asyncio.Event()
    t2_ready_to_land = asyncio.Event()

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        task_id = env.get("DOP_TASK_ID", "")
        if cmd == "impl T-2":
            await asyncio.wait_for(t1_in_land.wait(), timeout=BOUND_S)
            t2_ready_to_land.set()
            return ExecResult(0)
        if cmd == "gate" and task_id == "T-1":
            t1_in_land.set()
            await asyncio.wait_for(t2_ready_to_land.wait(), timeout=BOUND_S)
            await until(lambda: any(map(queued, engine._land_locks.values())), "T-2 at the land lock")
            return ExecResult(1, stderr="gate failed")
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(asyncio.wait_for(engine.run_wave(), timeout=BOUND_S))
    assert outcome.ok and outcome.landed, outcome.error
    by_unit = {u.unit_id: u for u in outcome.units}
    assert by_unit["T-1"].status == "failed" and not by_unit["T-1"].landed
    assert by_unit["T-2"].status == "ok" and by_unit["T-2"].landed


@pytest.mark.parametrize("park_mode", ["park_on_exit", "on_fail_park"])
def test_land_lock_released_on_park(tmp_path: Path, park_mode: str) -> None:
    """A unit whose `scheduler.land` parks releases the land lock so waiting units land."""
    if park_mode == "park_on_exit":
        wf = _wave_workflow(gate_extra={"park_on_exit": 75}, concurrency=2)
    else:
        wf = WorkflowSpec.model_validate(
            {
                "name": "land-park-demo",
                "entry": "build",
                "scheduler": {"land": "land"},
                "tasks": {"provider": "yaml", "transitions": {"landed": {"to": "done"}, "failure": {"to": "blocked"}}},
                "modules": {
                    "impl": {"type": "exec", "cmd": "impl {{task.id}}"},
                    "rebase": {"type": "exec", "cmd": "rebase"},
                    "gate": {"type": "exec", "cmd": "gate"},
                    "repair": {"type": "exec", "cmd": "repair"},
                    "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "merge"},
                },
                "flows": {
                    "build": [{"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"}],
                    "unit": [{"use": "impl"}],
                    "land": [
                        {"use": "rebase"},
                        {"use": "gate", "on_fail": {"call": "repair", "max": 1, "park": True}},
                        {"use": "merge"},
                    ],
                },
            }
        )
    t1_in_land = asyncio.Event()
    t2_ready_to_land = asyncio.Event()

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        task_id = env.get("DOP_TASK_ID", "")
        if cmd == "impl T-2":
            await asyncio.wait_for(t1_in_land.wait(), timeout=BOUND_S)
            t2_ready_to_land.set()
            return ExecResult(0)
        if cmd == "gate" and task_id == "T-1":
            t1_in_land.set()
            await asyncio.wait_for(t2_ready_to_land.wait(), timeout=BOUND_S)
            await until(lambda: any(map(queued, engine._land_locks.values())), "T-2 at the land lock")
            return ExecResult(75 if park_mode == "park_on_exit" else 1, stderr="base dirty")
        if cmd == "repair" and task_id == "T-1":
            return ExecResult(1, stderr="cannot repair")
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    outcome = asyncio.run(asyncio.wait_for(engine.run_wave(), timeout=BOUND_S))
    assert outcome.parked
    by_unit = {u.unit_id: u for u in outcome.units}
    assert by_unit["T-1"].status == "interrupted" and not by_unit["T-1"].landed
    assert by_unit["T-2"].status == "ok" and by_unit["T-2"].landed


@pytest.mark.order_free
def test_land_lock_released_on_cancellation(tmp_path: Path) -> None:
    """Cancelling a unit run while it executes `scheduler.land` releases the land lock for waiting units."""
    wf = _wave_workflow(concurrency=2)
    t1_in_land = asyncio.Event()
    t2_built = asyncio.Event()

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        task_id = env.get("DOP_TASK_ID", "")
        if cmd == "impl T-2":
            await asyncio.wait_for(t1_in_land.wait(), timeout=BOUND_S)
            t2_built.set()
            return ExecResult(0)
        if cmd == "gate" and task_id == "T-1":
            t1_in_land.set()
            await asyncio.Event().wait()  # block until cancelled
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    ws_provider = FakeWorkspaceProvider(tmp_path / "lanes", shared=False)
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=ws_provider,
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    wave_ws = Workspace(lane="wave-1", path=tmp_path / "lanes" / "wave-1", branch="wave-1", base_name="main")
    wave_info = WaveInfo(id="wave-1", units=["T-1", "T-2"])
    link1 = UnitLink(wave=wave_info, flow="unit", wave_ws=wave_ws, outputs={})
    link2 = UnitLink(wave=wave_info, flow="unit", wave_ws=wave_ws, outputs={})

    async def drive() -> Any:
        task1 = asyncio.create_task(engine.run(only_task="T-1", unit=link1))
        task2 = asyncio.create_task(engine.run(only_task="T-2", unit=link2))
        await asyncio.wait_for(t2_built.wait(), timeout=BOUND_S)
        await until(lambda: any(map(queued, engine._land_locks.values())), "T-2 at the land lock")
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1
        return await asyncio.wait_for(task2, timeout=BOUND_S)

    outcome2 = asyncio.run(drive())
    assert outcome2.ok and outcome2.landed


@pytest.mark.order_free
def test_units_targeting_different_branches_land_in_parallel(tmp_path: Path) -> None:
    """The land lock is scoped per target branch, so units landing onto distinct branches do not block each other."""
    wf = _wave_workflow(concurrency=2)
    t1_in_gate = asyncio.Event()
    t2_in_gate = asyncio.Event()

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        task_id = env.get("DOP_TASK_ID", "")
        if cmd == "gate" and task_id == "T-1":
            t1_in_gate.set()
            await asyncio.wait_for(t2_in_gate.wait(), timeout=BOUND_S)
        elif cmd == "gate" and task_id == "T-2":
            t2_in_gate.set()
            await asyncio.wait_for(t1_in_gate.wait(), timeout=BOUND_S)
        return ExecResult(0)

    tasks = _tasks(tmp_path / "tasks.yaml", "T-1", "T-2")
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        exec_runner=exec_runner,
        installed_harnesses=["claude"],
    )
    wave_ws_a = Workspace(lane="wave-a", path=tmp_path / "lanes" / "wave-a", branch="wave-a", base_name="main")
    wave_ws_b = Workspace(lane="wave-b", path=tmp_path / "lanes" / "wave-b", branch="wave-b", base_name="main")
    link1 = UnitLink(wave=WaveInfo(id="wave-a", units=["T-1"]), flow="unit", wave_ws=wave_ws_a, outputs={})
    link2 = UnitLink(wave=WaveInfo(id="wave-b", units=["T-2"]), flow="unit", wave_ws=wave_ws_b, outputs={})

    async def drive() -> tuple[Any, Any]:
        return await asyncio.gather(
            engine.run(only_task="T-1", unit=link1),
            engine.run(only_task="T-2", unit=link2),
        )

    out1, out2 = asyncio.run(drive())
    assert out1.ok and out1.landed
    assert out2.ok and out2.landed
