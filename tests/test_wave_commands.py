"""`dop wave add`, `drop`, `move` and `refresh` change the units and start order of a running pool, each
journaled on the wave run; `dop move` lifts the path rule for a waiting unit of a pool."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave import Execs, _data, _engine, _events
from test_wave_lane_gone import VanishingLanes
from typer.testing import CliRunner
from waits import BOUND_S, BoardReads, journaled, until

from dopflow_yaml.provider import YamlTaskProvider


def _tasks(path: Path, *tasks: dict[str, Any]) -> YamlTaskProvider:
    items = [{"status": "ready", "title": t["id"], **t} for t in tasks]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return YamlTaskProvider(path)

pytestmark = pytest.mark.usefixtures("pool_order")

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import (
    STATE_FILE,
    EventJournal,
    PoolEndedEvent,
    PoolUnitAddedEvent,
    PoolUnitDroppedEvent,
    PoolUnitMovedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
)
from dopflow.moves import MoveUsedEvent, read_moves
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow.wave_commands import units_to_take_back
from dopflow.wave_view import build_wave_view


class GatedHarness:
    """Fake harness whose sessions pause on a gate per task so tests can run CLI commands while a
    unit is mid-session."""

    name = "claude"
    supports_subagents = False

    def __init__(self) -> None:
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}
        self.order: list[str] = []
        self.active = 0
        self.peak = 0

    def gate(self, task_id: str) -> tuple[asyncio.Event, asyncio.Event]:
        started = self.started.setdefault(task_id, asyncio.Event())
        rel = self.release.setdefault(task_id, asyncio.Event())
        return started, rel

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        task_id = req.env["DOP_TASK_ID"]
        self.order.append(task_id)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            if task_id in self.started:
                self.started[task_id].set()
            if task_id in self.release:
                await self.release[task_id].wait()
            else:
                await asyncio.sleep(0.01)
            return SessionResult(ok=True, session_id=f"s-{task_id}", text="done")
        finally:
            self.active -= 1

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None


def _wf_file(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _invoke(*args: str) -> Any:
    return CliRunner().invoke(app, list(args), env={"COLUMNS": "200"})


def _wave_engine(
    data: dict[str, Any],
    tmp_path: Path,
    tasks: Any,
    harness: Any,
    execs: Execs | None = None,
    *,
    wf_path: Path | None = None,
) -> StepEngine:
    wf = WorkflowSpec.model_validate(data)
    eng = _engine(wf, tmp_path, tasks, harness, execs or Execs())
    if wf_path is not None:
        eng.workflow_path = wf_path
        eng.workflow_source = wf_path.read_bytes()
    eng.wave_poll_s = 0.05
    return eng


async def _wait_for_events(
    eng: StepEngine,
    predicate: Callable[[list[Any]], bool],
) -> None:
    """Wait until the wave journal satisfies ``predicate`` or fail after `BOUND_S`."""

    def reached() -> bool:
        assert eng._wave_state is not None and eng._wave_state.run_id
        events_path = eng.runs_dir / eng._wave_state.run_id / "events.jsonl"
        return predicate(_events(events_path) if events_path.is_file() else [])

    await until(reached, "wave events")


# ------------------------------------------------------------------ AC #1: add, drop, move


@pytest.mark.order_free
def test_wave_add_adds_a_unit_to_a_running_pool_and_journals_it(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1", "status": "ready"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        # Intake refuses T-2 while blocked
        refused = _invoke(
            "wave",
            "add",
            "T-2",
            "--workflow",
            str(wf_path),
            "--tasks",
            str(tasks_path),
            "--runs-dir",
            str(eng.runs_dir),
        )
        assert refused.exit_code == 1, refused.output
        assert "intake" in refused.output.lower()

        # Make T-2 ready on the board and add it to the running pool
        provider.set_status("T-2", "ready")
        added = _invoke(
            "wave",
            "add",
            "T-2",
            "--workflow",
            str(wf_path),
            "--tasks",
            str(tasks_path),
            "--runs-dir",
            str(eng.runs_dir),
        )
        assert added.exit_code == 0, added.output
        await _wait_for_events(
            eng,
            lambda evs: any(isinstance(e, PoolUnitAddedEvent) and e.unit == "T-2" for e in evs),
        )
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    events = _events(outcome.events_path)
    added_events = [e for e in events if isinstance(e, PoolUnitAddedEvent)]
    assert len(added_events) == 1
    assert added_events[0].unit == "T-2"
    assert added_events[0].node_id == "build/lanes"
    ended = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert ended.landed == ["T-1", "T-2"]
    assert harness.order == ["T-1", "T-2"]


@pytest.mark.order_free
def test_wave_drop_removes_a_waiting_unit_and_journals_it(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        dropped = _invoke("wave", "drop", "T-2", "--runs-dir", str(eng.runs_dir))
        assert dropped.exit_code == 0, dropped.output
        await _wait_for_events(
            eng,
            lambda evs: any(isinstance(e, PoolUnitDroppedEvent) and e.unit == "T-2" for e in evs),
        )
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    events = _events(outcome.events_path)
    dropped_events = [e for e in events if isinstance(e, PoolUnitDroppedEvent)]
    assert len(dropped_events) == 1
    assert dropped_events[0].unit == "T-2"
    ended = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert ended.landed == ["T-1", "T-3"]
    assert ended.not_landed == []
    assert harness.order == ["T-1", "T-3"]


@pytest.mark.order_free
def test_wave_move_up_and_down_reorder_waiting_units_and_journal_it(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"}, {"id": "T-4"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        # Waiting order is [T-2, T-3, T-4]. Move T-4 up -> [T-2, T-4, T-3], then T-2 down -> [T-4, T-2, T-3]
        r1 = _invoke("wave", "move", "T-4", "--up", "--runs-dir", str(eng.runs_dir))
        assert r1.exit_code == 0, r1.output
        await _wait_for_events(
            eng,
            lambda evs: sum(1 for e in evs if isinstance(e, PoolUnitMovedEvent)) >= 1,
        )
        r2 = _invoke("wave", "move", "T-2", "--down", "--runs-dir", str(eng.runs_dir))
        assert r2.exit_code == 0, r2.output
        await _wait_for_events(
            eng,
            lambda evs: sum(1 for e in evs if isinstance(e, PoolUnitMovedEvent)) >= 2,
        )
        # Check wave_view reflects the new waiting order while running
        view = build_wave_view(eng.runs_dir, EventJournal(eng.runs_dir / eng._wave_state.run_id), live=True)  # type: ignore[union-attr]
        assert view["pools"][0]["waiting"] == ["T-4", "T-2", "T-3"]
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    events = _events(outcome.events_path)
    moved_events = [e for e in events if isinstance(e, PoolUnitMovedEvent)]
    assert [(e.unit, e.direction, e.order) for e in moved_events] == [
        ("T-4", "up", ["T-2", "T-4", "T-3"]),
        ("T-2", "down", ["T-4", "T-2", "T-3"]),
    ]
    assert harness.order == ["T-1", "T-4", "T-2", "T-3"]


def test_wave_move_still_obeys_dependencies_and_path_rule(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 2
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    # T-1 runs on src/a.py; T-2 has no overlap; T-3 overlaps T-1 and T-4 depends on T-2
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/b.py"]},
        {"id": "T-3", "paths": ["src/a.py"]},
        {"id": "T-4", "dependencies": ["T-2"], "paths": ["src/c.py"]},
    )
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    t2_started, t2_release = harness.gate("T-2")
    t4_started, t4_release = harness.gate("T-4")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        await asyncio.wait_for(t2_started.wait(), timeout=BOUND_S)
        # Move T-4 up ahead of T-3; T-4 still waits for T-2, T-3 still waits for T-1's path
        r = _invoke("wave", "move", "T-4", "--up", "--runs-dir", str(eng.runs_dir))
        assert r.exit_code == 0, r.output
        await _wait_for_events(
            eng,
            lambda evs: any(isinstance(e, PoolUnitMovedEvent) and e.unit == "T-4" for e in evs),
        )
        assert harness.order == ["T-1", "T-2"]
        # Release T-2: T-4's dependency is now met and its path doesn't overlap T-1, so T-4 starts before T-3
        t2_release.set()
        await asyncio.wait_for(t4_started.wait(), timeout=BOUND_S)
        assert "T-4" in harness.order and "T-3" not in harness.order
        t4_release.set()
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    assert harness.order == ["T-1", "T-2", "T-4", "T-3"]


# ------------------------------------------------------------------ AC #2: refusals


@pytest.mark.order_free
def test_wave_drop_refuses_running_unit_and_names_its_unit_run(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> tuple[Any, Any]:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        res = _invoke("wave", "drop", "T-1", "--runs-dir", str(eng.runs_dir))
        t1_release.set()
        outcome = await asyncio.wait_for(wave_task, timeout=BOUND_S)
        return res, outcome

    res, outcome = asyncio.run(run())
    assert res.exit_code == 1, res.output
    events = _events(outcome.events_path)
    started = next(e for e in events if isinstance(e, UnitRunStartedEvent) and e.unit == "T-1")
    assert started.run_id and started.run_id in res.output


@pytest.mark.order_free
def test_wave_commands_refuse_without_running_wave_or_after_pool_ended(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    runs_dir = tmp_path / "runs"

    # 1. No running wave at all
    for cmd in (
        ["wave", "add", "T-1", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(runs_dir)],
        ["wave", "drop", "T-1", "--runs-dir", str(runs_dir)],
        ["wave", "move", "T-1", "--up", "--runs-dir", str(runs_dir)],
    ):
        res = _invoke(*cmd)
        assert res.exit_code == 1, (cmd, res.output)

    # 2. Scheduler mode running (no wave key in scheduler.json)
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / STATE_FILE).write_text(
        json.dumps({"pid": os.getpid(), "workflow": "non-wave", "units": {}, "waiting": []}),
        encoding="utf-8",
    )
    for cmd in (
        ["wave", "add", "T-1", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(runs_dir)],
        ["wave", "drop", "T-1", "--runs-dir", str(runs_dir)],
        ["wave", "move", "T-1", "--up", "--runs-dir", str(runs_dir)],
    ):
        res = _invoke(*cmd)
        assert res.exit_code == 1, (cmd, res.output)

    # 3. After the pool has ended (both while finish step runs AND after wave ends)
    (runs_dir / "scheduler.json").unlink()
    finish_started = asyncio.Event()
    finish_release = asyncio.Event()

    class GatedFinishExecs(Execs):
        async def __call__(self, cmd: str, cwd: Path, env: dict[str, str], **kw: Any) -> Any:
            if cmd.startswith("finish"):
                finish_started.set()
                await finish_release.wait()
            return await super().__call__(cmd, cwd, env, **kw)

    eng = _wave_engine(data, tmp_path, provider, GatedHarness(), GatedFinishExecs(), wf_path=wf_path)
    _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"})

    async def run() -> list[Any]:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(finish_started.wait(), timeout=BOUND_S)
        during_finish = [
            _invoke("wave", "add", "T-2", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir)),
            _invoke("wave", "drop", "T-1", "--runs-dir", str(eng.runs_dir)),
            _invoke("wave", "move", "T-1", "--up", "--runs-dir", str(eng.runs_dir)),
        ]
        finish_release.set()
        await asyncio.wait_for(wave_task, timeout=BOUND_S)
        return during_finish

    during_finish = asyncio.run(run())
    for res in during_finish:
        assert res.exit_code == 1, res.output
        assert "ended" in res.output.lower()

    # And after the wave has finished
    for cmd in (
        ["wave", "add", "T-2", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir)],
        ["wave", "drop", "T-1", "--runs-dir", str(eng.runs_dir)],
        ["wave", "move", "T-1", "--up", "--runs-dir", str(eng.runs_dir)],
    ):
        res = _invoke(*cmd)
        assert res.exit_code == 1, (cmd, res.output)


# ------------------------------------------------------------------ AC #3: dop move on a pool


def test_dop_move_lifts_path_rule_for_a_waiting_unit_of_a_pool(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 2
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/a.py"]},
    )
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    t2_started, t2_release = harness.gate("T-2")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        # T-2 is held back by the path rule while T-1 runs: the pool decided on both before T-1's
        # session started
        assert not journaled(eng.runs_dir, UnitRunStartedEvent, unit="T-2")

        # `dop move T-2` lifts the path rule
        res = _invoke(
            "move",
            "T-2",
            "--workflow",
            str(wf_path),
            "--tasks",
            str(tasks_path),
            "--runs-dir",
            str(eng.runs_dir),
        )
        assert res.exit_code == 0, res.output
        assert "T-1: src/a.py overlaps src/a.py" in res.output

        # T-2 starts while T-1 is still running!
        await asyncio.wait_for(t2_started.wait(), timeout=BOUND_S)
        assert harness.peak == 2
        t1_release.set()
        t2_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    moves = read_moves(eng.runs_dir)
    assert any(isinstance(m, MoveUsedEvent) and m.task_id == "T-2" for m in moves)


@pytest.mark.order_free
def test_dop_move_on_a_pool_unit_still_waits_for_dependencies(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 2
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "dependencies": ["T-1"], "paths": ["src/a.py"]},
    )
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    t2_started, t2_release = harness.gate("T-2")
    board = BoardReads(provider)
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        res = _invoke(
            "move",
            "T-2",
            "--workflow",
            str(wf_path),
            "--tasks",
            str(tasks_path),
            "--runs-dir",
            str(eng.runs_dir),
        )
        assert res.exit_code == 0, res.output
        await board.more(1)  # the pool sees the move and reads the board for it
        # Dependency T-1 has not landed yet, so T-2 still waits despite `dop move`
        assert not journaled(eng.runs_dir, UnitRunStartedEvent, unit="T-2")
        t1_release.set()
        await asyncio.wait_for(t2_started.wait(), timeout=BOUND_S)
        t2_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    assert harness.peak == 1
    assert harness.order == ["T-1", "T-2"]


@pytest.mark.order_free
def test_wave_move_up_overrides_critical_path_order(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    # default order is critical-path: C1 (rank 2) comes before L1 (rank 1)
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "A1"},
        {"id": "A2", "dependencies": ["A1"]},
        {"id": "A3", "dependencies": ["A2"]},  # A1 has rank 3 -> starts first
        {"id": "C1"},
        {"id": "C2", "dependencies": ["C1"]},  # C1 has rank 2
        {"id": "L1"},  # L1 has rank 1
    )
    harness = GatedHarness()
    a1_started, a1_release = harness.gate("A1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(a1_started.wait(), timeout=BOUND_S)
        # Waiting critical-path order starts with [C1, A2, C2, A3, L1] (or similar); move L1 up to the top
        for _ in range(4):
            r = _invoke("wave", "move", "L1", "--up", "--runs-dir", str(eng.runs_dir))
            assert r.exit_code == 0, r.output
        await _wait_for_events(
            eng,
            lambda evs: sum(1 for e in evs if isinstance(e, PoolUnitMovedEvent) and e.unit == "L1") >= 4,
        )
        a1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    # L1 starts right after A1, ahead of C1 and A2
    assert harness.order[:2] == ["A1", "L1"]


@pytest.mark.order_free
def test_wave_add_and_drop_work_for_multi_task_units_and_default_workflow(tmp_path: Path) -> None:
    data = _data()
    data["units"] = {"by": "parent"}
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "parent_id": "P-1"},
        {"id": "T-2a", "parent_id": "P-2"},
        {"id": "T-2b", "parent_id": "P-2", "dependencies": ["T-2a"]},
        {"id": "T-3a", "parent_id": "P-3", "status": "blocked"},
        {"id": "T-3b", "parent_id": "P-3", "status": "blocked", "dependencies": ["T-3a"]},
    )
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        # Drop unit P-2 by naming one of its tasks
        r_drop = _invoke("wave", "drop", "T-2b", "--runs-dir", str(eng.runs_dir))
        assert r_drop.exit_code == 0, r_drop.output
        # Admit P-3's tasks and add P-3 by naming T-3b (without --workflow: defaults to running wave's)
        provider.set_status("T-3a", "ready")
        provider.set_status("T-3b", "ready")
        r_add = _invoke("wave", "add", "T-3b", "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))
        assert r_add.exit_code == 0, r_add.output
        await _wait_for_events(
            eng,
            lambda evs: any(isinstance(e, PoolUnitDroppedEvent) and e.unit == "P-2" for e in evs)
            and any(isinstance(e, PoolUnitAddedEvent) and e.unit == "P-3" for e in evs),
        )
        # Adding P-3 again is refused
        r_dup = _invoke("wave", "add", "T-3a", "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))
        assert r_dup.exit_code == 1, r_dup.output
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    events = _events(outcome.events_path)
    added = next(e for e in events if isinstance(e, PoolUnitAddedEvent))
    assert added.unit == "P-3" and added.unit_tasks == ["T-3a", "T-3b"]
    dropped = next(e for e in events if isinstance(e, PoolUnitDroppedEvent))
    assert dropped.unit == "P-2"
    ended = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert ended.landed == ["P-1", "P-3"]
    assert harness.order == ["T-1", "T-3a", "T-3b"]


@pytest.mark.order_free
def test_wave_resume_replays_added_dropped_and_moved_units_from_journal(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1"},
        {"id": "T-2"},
        {"id": "T-3"},
        {"id": "T-4", "status": "blocked"},
    )
    harness1 = GatedHarness()
    t1_started, _ = harness1.gate("T-1")
    eng1 = _wave_engine(data, tmp_path, provider, harness1, wf_path=wf_path)

    async def interrupt_after_changes() -> None:
        wave_task = asyncio.create_task(eng1.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        provider.set_status("T-4", "ready")
        assert _invoke("wave", "drop", "T-2", "--runs-dir", str(eng1.runs_dir)).exit_code == 0
        assert (
            _invoke("wave", "add", "T-4", "--tasks", str(tasks_path), "--runs-dir", str(eng1.runs_dir)).exit_code == 0
        )
        await _wait_for_events(
            eng1,
            lambda evs: any(isinstance(e, PoolUnitDroppedEvent) and e.unit == "T-2" for e in evs)
            and any(isinstance(e, PoolUnitAddedEvent) and e.unit == "T-4" for e in evs),
        )
        assert _invoke("wave", "move", "T-4", "--up", "--runs-dir", str(eng1.runs_dir)).exit_code == 0
        await _wait_for_events(
            eng1,
            lambda evs: any(isinstance(e, PoolUnitMovedEvent) and e.unit == "T-4" for e in evs),
        )
        wave_task.cancel()
        try:
            await wave_task
        except asyncio.CancelledError:
            pass

    asyncio.run(interrupt_after_changes())

    # Resume the wave: T-1 continues, then T-4 runs before T-3, and T-2 stays dropped
    harness2 = GatedHarness()
    eng2 = _wave_engine(data, tmp_path, provider, harness2, wf_path=wf_path)
    outcome = asyncio.run(eng2.run_wave(resume=True))
    assert outcome.ok, outcome.error
    ended = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
    assert ended.landed == ["T-1", "T-4", "T-3"]
    assert harness2.order == ["T-1", "T-4", "T-3"]


@pytest.mark.order_free
def test_wave_move_validates_direction_flags_and_running_unit(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> tuple[Any, Any, Any, Any]:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        neither = _invoke("wave", "move", "T-2", "--runs-dir", str(eng.runs_dir))
        both = _invoke("wave", "move", "T-2", "--up", "--down", "--runs-dir", str(eng.runs_dir))
        running = _invoke("wave", "move", "T-1", "--up", "--runs-dir", str(eng.runs_dir))
        t1_release.set()
        outcome = await asyncio.wait_for(wave_task, timeout=BOUND_S)
        return neither, both, running, outcome

    neither, both, running, outcome = asyncio.run(run())
    assert neither.exit_code == 1
    assert both.exit_code == 1
    assert running.exit_code == 1
    started = next(e for e in _events(outcome.events_path) if isinstance(e, UnitRunStartedEvent) and e.unit == "T-1")
    assert started.run_id and started.run_id in running.output


def test_wave_add_arriving_during_list_tasks_wakes_pool_without_waiting_for_running_unit(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 2
    data["flows"]["build"][1]["order"] = "board"
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "paths": ["src/a.py"]},
        {"id": "T-2", "paths": ["src/a.py"]},
        {"id": "T-3", "status": "blocked", "paths": ["src/c.py"]},
    )
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    t3_started, t3_release = harness.gate("T-3")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    # Inject a `dop wave add T-3` right inside `list_tasks()` on the pool's first iteration
    # (after `apply_commands()` has already run, before `wait_for_running()` is entered).
    orig_list = provider.list_tasks
    injected = False

    def hooking_list(query: dict[str, Any] | None = None) -> list[Any]:
        nonlocal injected
        res = orig_list(query)
        if not injected and eng._wave_state is not None and eng._wave_state.run_id:
            wave_journal = EventJournal(eng.runs_dir / eng._wave_state.run_id)
            if wave_journal.events_path.is_file() and any(
                getattr(e, "event", None) == "pool_started" for e in wave_journal.read_events()
            ):
                injected = True
                provider.set_status("T-3", "ready")
                r = _invoke(
                    "wave",
                    "add",
                    "T-3",
                    "--workflow",
                    str(wf_path),
                    "--tasks",
                    str(tasks_path),
                    "--runs-dir",
                    str(eng.runs_dir),
                )
                assert r.exit_code == 0, r.output
        return res

    provider.list_tasks = hooking_list  # type: ignore[method-assign]

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        # T-3 must start while T-1 is still held on its gate (not waiting for T-1 to finish)
        await asyncio.wait_for(t3_started.wait(), timeout=BOUND_S)
        t1_release.set()
        t3_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    assert injected
    ended = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
    assert set(ended.landed) == {"T-1", "T-2", "T-3"}


@pytest.mark.order_free
def test_wave_add_arriving_just_before_last_running_unit_finishes_is_not_dropped(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.wave_poll_s = 10.0  # ensure poll timer does NOT fire before T-1 finishes

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        provider.set_status("T-2", "ready")
        r = _invoke(
            "wave",
            "add",
            "T-2",
            "--workflow",
            str(wf_path),
            "--tasks",
            str(tasks_path),
            "--runs-dir",
            str(eng.runs_dir),
        )
        assert r.exit_code == 0, r.output
        # Release T-1 immediately without waiting for poll_s; T-1 finishes while pending is empty
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    events = _events(outcome.events_path)
    assert any(isinstance(e, PoolUnitAddedEvent) and e.unit == "T-2" for e in events)
    ended = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert ended.landed == ["T-1", "T-2"]


def test_wave_refresh_takes_back_units_that_did_not_land_and_their_dependents(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 2
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]})

    class FailOnce(GatedHarness):
        async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
            if req.env["DOP_TASK_ID"] == "T-2" and "T-2" not in self.order:
                self.order.append("T-2")
                return SessionResult(ok=False, end_kind="error", error="impl of T-2 failed")
            return await super().run(req, on_event=on_event)

    harness = FailOnce()
    t1_started, t1_release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    args = ("wave", "refresh", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))

    async def ended(unit: str) -> None:
        await until(lambda: journaled(eng.runs_dir, UnitRunEndedEvent, unit=unit), f"{unit} ended")

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(t1_started.wait(), timeout=BOUND_S)
        await ended("T-3")
        # the failure transition blocked T-2, so nothing is admitted to come back
        refused = _invoke(*args)
        assert refused.exit_code == 1, refused.output
        provider.set_status("T-2", "ready")
        r = _invoke(*args)
        assert r.exit_code == 0, r.output
        t1_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    pool_end = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
    assert sorted(pool_end.landed) == ["T-1", "T-2", "T-3"]
    assert pool_end.not_landed == []
    assert sorted((u.unit_id, u.status) for u in outcome.units) == [("T-1", "ok"), ("T-2", "ok"), ("T-3", "ok")]
    view = build_wave_view(eng.runs_dir, EventJournal(outcome.events_path.parent))
    assert {u["id"]: u["status"] for u in view["pools"][0]["units"]} == {"T-1": "ok", "T-2": "ok", "T-3": "ok"}


def test_wave_refresh_counts_no_dependency_as_met_by_a_removed_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data()
    data["units"] = {"by": "parent"}
    data["tasks"]["transitions"]["success"] = {"to": "in_review"}
    data["flows"]["build"][1]["concurrency"] = 2
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "parent_id": "P"},
        {"id": "T-2", "parent_id": "P", "dependencies": ["T-1"]},
        {"id": "Z-1"},
    )

    class FailOnce(GatedHarness):
        async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
            if req.env["DOP_TASK_ID"] == "T-2" and "T-2" not in self.order:
                self.order.append("T-2")
                return SessionResult(ok=False, end_kind="error", error="impl of T-2 failed")
            return await super().run(req, on_event=on_event)

    harness = FailOnce()
    z_started, z_release = harness.gate("Z-1")
    lanes = VanishingLanes(tmp_path / "lanes")
    monkeypatch.setattr("dopflow.cli._workspace_provider", lambda repo, policy: lanes)
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.workspace = lanes
    args = ("wave", "refresh", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(z_started.wait(), timeout=BOUND_S)
        await until(lambda: journaled(eng.runs_dir, UnitRunEndedEvent, unit="P"), "P ended")
        provider.set_status("T-2", "ready")
        lanes.gone = lambda: True
        refused = _invoke(*args)
        assert refused.exit_code == 1, refused.output
        assert "the intake admits no new unit" in " ".join(refused.output.split())
        lanes.gone = lambda: False
        taken = _invoke(*args)
        assert taken.exit_code == 0 and "P back: T-2" in taken.output, taken.output
        z_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error


@pytest.mark.order_free
def test_wave_refresh_refuses_a_scheduler_that_predates_it(tmp_path: Path) -> None:
    data = _data()
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(tasks_path, {"id": "T-1"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        state_path = eng.runs_dir / STATE_FILE
        state = json.loads(state_path.read_text(encoding="utf-8"))
        del state["wave_commands"]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        r = _invoke("wave", "refresh", "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))
        assert r.exit_code == 1 and "predates" in r.output, r.output
        assert not (eng.runs_dir / str(state["wave"]) / "wave_commands.jsonl").exists()
        release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    assert asyncio.run(run()).ok


@pytest.mark.order_free
def test_wave_refresh_keeps_a_unit_the_board_forms_under_another_id_now() -> None:
    back = units_to_take_back(
        {"P-1": ["P-1.2"], "T-2": ["T-2"]},
        {"P-1.2": ["P-1.2"], "T-2": ["T-2"]},
        {"P-1.2": [], "T-2": ["P-1.2"]},
        set(),
    )
    assert back == {"P-1": ["P-1.2"], "T-2": ["T-2"]}


def test_wave_refresh_without_repo_uses_the_running_waves_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from dopflow_git_worktree.workspace import GitWorktreeProvider

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", "t"],
        ["git", "config", "user.email", "t@e"],
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(args, cwd=repo, check=True)
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=other_repo, check=True)

    data = _data()
    data["units"] = {"by": "parent"}
    data["tasks"]["transitions"]["success"] = {"to": "in_review"}
    data["flows"]["build"][1]["concurrency"] = 2
    wf_path = _wf_file(tmp_path, data)
    tasks_path = tmp_path / "tasks.yaml"
    provider = _tasks(
        tasks_path,
        {"id": "T-1", "parent_id": "P"},
        {"id": "T-2", "parent_id": "P", "dependencies": ["T-1"]},
        {"id": "Z-1"},
    )

    class FailOnce(GatedHarness):
        async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
            if req.env["DOP_TASK_ID"] == "T-2" and "T-2" not in self.order:
                self.order.append("T-2")
                return SessionResult(ok=False, end_kind="error", error="impl of T-2 failed")
            return await super().run(req, on_event=on_event)

    harness = FailOnce()
    z_started, z_release = harness.gate("Z-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.workspace = GitWorktreeProvider(repo)
    refresh_args = ("wave", "refresh", "--workflow", str(wf_path), "--tasks", str(tasks_path), "--runs-dir", str(eng.runs_dir))

    async def run() -> Any:
        wave_task = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(z_started.wait(), timeout=BOUND_S)
        await until(lambda: journaled(eng.runs_dir, UnitRunEndedEvent, unit="P"), "P ended")
        provider.set_status("T-2", "ready")
        monkeypatch.chdir(other_repo)
        taken = _invoke(*refresh_args)
        assert taken.exit_code == 0 and "P back: T-2" in taken.output, taken.output
        z_release.set()
        return await asyncio.wait_for(wave_task, timeout=BOUND_S)

    assert asyncio.run(run()).ok
