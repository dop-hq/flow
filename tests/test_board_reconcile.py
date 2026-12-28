"""The board and the journal stay in step when a board access fails: a failed write after a landing
is reported apart from the run's outcome, the next start or resume writes what an ended run still
owes, and a wave command that cannot read the board is retried beside the running units."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

import pytest
from test_wave import Execs, FakeHarness, _data, _engine, _events
from waits import BOUND_S, until

from dopflow.engine import NoWaveToResume, StepEngine
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    PoolUnitAddedEvent,
    RunCompletedEvent,
)
from dopflow.scheduler import Scheduler
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow.wave_commands import WaveAddCommand, append_wave_command, read_wave_commands

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


class Crash(BaseException):
    """The process dies inside a board write: no handler of dopflow's catches it."""


class Board(FakeTaskProvider):
    """A task board whose writes and reads fail on request."""

    def __init__(self, *tasks: dict[str, Any]) -> None:
        super().__init__([{"status": "ready", "title": t["id"], **t} for t in tasks])
        self.refuse: set[tuple[str, str]] = set()  # (task, status) writes that raise
        self.die: set[tuple[str, str]] = set()  # (task, status) writes that kill the process
        self.refuse_comments = False
        self.unreadable: dict[str, int] = {}  # task -> reads that raise

    def set_status(self, task_id: str, status: Any, note: str | None = None, owner: str | None = None) -> None:
        if (task_id, status) in self.die:
            raise Crash
        if (task_id, status) in self.refuse:
            raise RuntimeError("board locked")
        super().set_status(task_id, status, note, owner)

    def add_comment(self, task_id: str, body: str) -> None:
        if self.refuse_comments:
            raise RuntimeError("comments locked")
        super().add_comment(task_id, body)

    def get_task(self, task_id: str) -> Any:
        if self.unreadable.get(task_id, 0) > 0:
            self.unreadable[task_id] -= 1
            raise OSError("half-written board file")
        return super().get_task(task_id)

    def writes(self, task_id: str) -> list[str]:
        return [status for tid, status, *_ in self.status_updates if tid == task_id]


def _single(transitions: dict[str, Any] | None = None, *, cmd: str = "impl") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "single",
            "scheduler": {"land": "land"},
            "tasks": {
                "provider": "yaml",
                "transitions": transitions or {"landed": {"to": "done"}, "failure": {"to": "blocked"}},
            },
            "modules": {"impl": {"type": "exec", "cmd": cmd}, "merge": {"type": "exec", "cmd": "merge"}},
            "flows": {"build": [{"use": "impl"}], "land": [{"use": "merge"}]},
        }
    )


def _step_engine(wf: WorkflowSpec, tmp_path: Path, board: Board, execs: Execs | None = None) -> StepEngine:
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=execs or Execs(),
    )


def _transitions(events_path: Path, task_id: str) -> list[tuple[str, bool]]:
    return [
        (e.task_event, e.ok)
        for e in _events(events_path)
        if isinstance(e, BoardTransitionEvent) and e.task_id == task_id and e.task_event != "start"
    ]


def _only_run(tmp_path: Path, *, wave: bool = False) -> Path:
    paths = [
        p
        for p in sorted((tmp_path / "runs").glob("*/events.jsonl"))
        if (EventJournal(p.parent).reconstruct().wave_units is not None) == wave
    ]
    assert len(paths) == 1
    return paths[0]


def _dependent() -> Board:
    return Board({"id": "T-1"}, {"id": "T-2", "dependencies": ["T-1"]})


# ------------------------------------------------------------------ AC #1: a failed write after landing


def test_a_failed_board_write_of_a_landed_unit_keeps_it_landed_and_starts_its_dependents(tmp_path: Path) -> None:
    board = _dependent()
    board.refuse = {("T-1", "in_review")}
    harness = FakeHarness()
    eng = _engine(WorkflowSpec.model_validate(_data()), tmp_path, board, harness, Execs())

    outcome = asyncio.run(eng.run_wave())

    assert outcome.ok and outcome.landed, outcome.error
    first, second = outcome.units
    assert (first.unit_id, first.status, first.landed, first.error) == ("T-1", "ok", True, None)
    assert first.board_error == "T-1: board transition success failed: board locked"
    assert (second.unit_id, second.status, second.landed, second.board_error) == ("T-2", "ok", True, None)
    assert harness.tasks() == ["T-1", "T-2"]
    assert board.get_task("T-1").status == "done"


def test_a_failed_landed_write_of_a_wave_is_a_board_error_apart_from_its_outcome(tmp_path: Path) -> None:
    board = _dependent()
    board.refuse = {("T-1", "done")}
    eng = _engine(WorkflowSpec.model_validate(_data()), tmp_path, board, FakeHarness(), Execs())

    outcome = asyncio.run(eng.run_wave())

    assert outcome.ok and outcome.landed and outcome.error is None
    assert outcome.board_error == "T-1: board transition landed failed: board locked"
    assert board.get_task("T-2").status == "done"


def test_a_failed_board_write_of_a_landed_run_is_a_board_error_apart_from_its_outcome(tmp_path: Path) -> None:
    board = Board({"id": "T-1"})
    board.refuse = {("T-1", "done")}

    outcome = asyncio.run(_step_engine(_single(), tmp_path, board).run(only_task="T-1"))

    assert outcome.ok and outcome.landed and outcome.error is None
    assert outcome.board_error == "T-1: board transition landed failed: board locked"


def test_the_scheduler_starts_the_dependents_of_a_task_whose_landed_write_failed(tmp_path: Path) -> None:
    board = _dependent()
    board.refuse = {("T-1", "done")}
    eng = _step_engine(_single(), tmp_path, board)

    outcome = asyncio.run(Scheduler(eng, tasks=board).run())

    assert [(u.unit_id, u.ok) for u in outcome.units] == [("T-1", True), ("T-2", True)]
    assert outcome.units[0].board_error is not None


# ------------------------------------------------------------------ AC #2: making up missing writes


@pytest.mark.parametrize(("execs", "status"), [(Execs(), "done"), (Execs(fail={"impl"}), "blocked")])
def test_the_next_start_writes_the_transition_a_crash_left_out_once(
    tmp_path: Path, execs: Execs, status: str
) -> None:
    board = Board({"id": "T-1"})
    board.die = {("T-1", status)}
    with pytest.raises(Crash):
        asyncio.run(_step_engine(_single(), tmp_path, board, execs).run(only_task="T-1"))
    events = _only_run(tmp_path)
    assert any(isinstance(e, RunCompletedEvent) for e in _events(events))
    assert board.get_task("T-1").status == "in_progress"

    board.die = set()
    assert _step_engine(_single(), tmp_path, board).reconcile_board() == 1
    assert _step_engine(_single(), tmp_path, board).reconcile_board() == 0

    assert board.writes("T-1") == ["in_progress", status]
    assert [ok for _, ok in _transitions(events, "T-1")] == [True]


def test_a_failed_write_is_made_up_without_repeating_the_part_that_succeeded(tmp_path: Path) -> None:
    wf = _single({"landed": {"to": "done", "labels": {"add": ["shipped"]}, "comment": "shipped {{task.id}}"}})
    board = Board({"id": "T-1"})
    board.refuse_comments = True
    asyncio.run(_step_engine(wf, tmp_path, board).run(only_task="T-1"))

    board.refuse_comments = False
    _step_engine(wf, tmp_path, board).reconcile_board()
    _step_engine(wf, tmp_path, board).reconcile_board()

    assert board.writes("T-1") == ["in_progress", "done"]
    assert board.label_edits == [("T-1", ["shipped"], [])]
    assert board.comments == [("T-1", "shipped T-1")]


@pytest.mark.parametrize("moved_to", ["ready", "todo"])
def test_a_task_moved_on_the_board_since_the_run_ended_is_left_alone(tmp_path: Path, moved_to: Any) -> None:
    board = Board({"id": "T-1"})
    board.refuse = {("T-1", "done")}
    asyncio.run(_step_engine(_single(), tmp_path, board).run(only_task="T-1"))
    board.refuse = set()
    board.get_task("T-1").status = moved_to

    _step_engine(_single(), tmp_path, board).reconcile_board()

    assert board.get_task("T-1").status == moved_to
    assert _step_engine(_single(), tmp_path, board).reconcile_board() == 0


def test_a_later_run_of_the_task_overtakes_what_an_earlier_one_owes(tmp_path: Path) -> None:
    board = Board({"id": "T-1"})
    board.refuse = {("T-1", "blocked")}
    asyncio.run(_step_engine(_single(), tmp_path, board, Execs(fail={"impl"})).run(only_task="T-1"))
    board.refuse = set()
    board.get_task("T-1").status = "ready"
    asyncio.run(_step_engine(_single(), tmp_path, board).run(only_task="T-1"))

    assert _step_engine(_single(), tmp_path, board).reconcile_board() == 0
    assert board.get_task("T-1").status == "done"


def test_dop_resume_writes_the_landed_transitions_a_crashed_wave_left_out(tmp_path: Path) -> None:
    board = _dependent()
    board.die = {("T-1", "done")}
    wf = WorkflowSpec.model_validate(_data())
    with pytest.raises(Crash):
        asyncio.run(_engine(wf, tmp_path, board, FakeHarness(), Execs()).run_wave())
    board.die = set()

    for _ in range(2):
        with pytest.raises(NoWaveToResume):
            asyncio.run(_engine(wf, tmp_path, board, FakeHarness(), Execs()).run_wave(resume=True))

    assert board.writes("T-1") == ["in_progress", "in_review", "done"]
    assert board.writes("T-2") == ["in_progress", "in_review", "done"]


def test_a_unit_run_s_missing_write_is_made_up_before_the_wave_s(tmp_path: Path) -> None:
    board = Board({"id": "T-1"})
    board.refuse = {("T-1", "in_review"), ("T-1", "done")}
    wf = WorkflowSpec.model_validate(_data())
    asyncio.run(_engine(wf, tmp_path, board, FakeHarness(), Execs()).run_wave())
    board.refuse = set()

    _engine(wf, tmp_path, board, FakeHarness(), Execs()).reconcile_board()

    assert board.writes("T-1") == ["in_progress", "in_review", "done"]


@pytest.mark.parametrize("fault", ["refuse", "die"])
def test_a_resumed_wave_that_fails_again_owes_its_failure_anew(tmp_path: Path, fault: str) -> None:
    board = Board({"id": "T-1"})
    wf = WorkflowSpec.model_validate(_data())
    red = Execs()

    async def finish_fails(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> Any:
        if cmd.startswith("finish"):
            red.fail.add(cmd)
        return await red(cmd, cwd, env)

    first = asyncio.run(_engine(wf, tmp_path, board, FakeHarness(), finish_fails).run_wave())
    assert not first.ok
    assert board.writes("T-1") == ["in_progress", "in_review", "blocked"]

    getattr(board, fault).add(("T-1", "blocked"))
    with contextlib.suppress(Crash):
        asyncio.run(_engine(wf, tmp_path, board, FakeHarness(), finish_fails).run_wave(resume=True))
    getattr(board, fault).clear()

    assert _engine(wf, tmp_path, board, FakeHarness(), Execs()).reconcile_board() == 1
    assert _engine(wf, tmp_path, board, FakeHarness(), Execs()).reconcile_board() == 0
    assert board.writes("T-1") == ["in_progress", "in_review", "blocked", "blocked"]


# ------------------------------------------------------------------ AC #3: a wave command that cannot read


@pytest.mark.parametrize(("failures", "applied"), [(2, True), (99, False)])
def test_a_wave_command_that_cannot_read_the_board_is_retried_beside_the_running_units(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failures: int, applied: bool
) -> None:
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    board = Board({"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    gate = asyncio.Event()

    class Held(FakeHarness):
        async def _run_session(self, req: Any, on_event: Any) -> Any:
            if req.env["DOP_TASK_ID"] == "T-1":
                run_dir = _only_run(tmp_path, wave=True).parent
                board.get_task("T-2").status = "ready"
                board.unreadable["T-2"] = failures
                append_wave_command(run_dir, WaveAddCommand(node_id="build/lanes", unit="T-2", task_id="T-2"))
                await until(
                    lambda: any(e.event == "wave_command_done" for e in read_wave_commands(run_dir)),
                    "the wave command to be done",
                )
                gate.set()
            return await super()._run_session(req, on_event)

    harness = Held()
    eng = _engine(WorkflowSpec.model_validate(data), tmp_path, board, harness, Execs())
    eng.wave_poll_s = 0.02

    with caplog.at_level(logging.WARNING, logger="dopflow.engine.wave"):
        outcome = asyncio.run(asyncio.wait_for(eng.run_wave(), timeout=BOUND_S))

    assert outcome.ok, outcome.error
    assert gate.is_set()
    assert "half-written board file" in caplog.text
    assert [u.unit_id for u in outcome.units] == (["T-1", "T-2"] if applied else ["T-1"])
    assert any(isinstance(e, PoolUnitAddedEvent) for e in _events(outcome.events_path)) is applied
