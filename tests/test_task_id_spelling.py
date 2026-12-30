"""A run and `dop reset` take any spelling of a task id the board knows and go on under the board's."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import EventJournal, RunStartedEvent, list_run_journals
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Task
from dopflow.resets import open_resets, read_resets
from dopflow.scheduler import Scheduler
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeRunnerAdapter, FakeTaskProvider, FakeWorkspaceProvider


class _LooseBoard(FakeTaskProvider):
    """A board that, like Backlog.md, knows a task by several spellings of its id."""

    def get_task(self, task_id: str) -> Task:
        return super().get_task(task_id.upper())


def _board() -> _LooseBoard:
    return _LooseBoard([{"id": "TASK-7", "title": "a", "status": "ready"}])


def _workflow(**over: Any) -> WorkflowSpec:
    data: dict[str, Any] = {
        "name": "spelling",
        "tasks": {"provider": "yaml"},
        "modules": {"impl": {"type": "agent", "prompt": "impl {{task.id}}"}},
        "flows": {"build": [{"use": "impl"}]},
    }
    data.update(over)
    return WorkflowSpec.model_validate(data)


def _engine(tmp_path: Path, board: FakeTaskProvider, *, hang: asyncio.Event | None = None, **over: Any) -> StepEngine:
    async def session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if hang is not None:
            hang.set()
            await asyncio.Event().wait()  # until cancelled
        return SessionResult(ok=True, session_id="s", text="done")

    harness = FakeRunnerAdapter("claude", handler=session)
    return StepEngine(
        _workflow(**over),
        runs_dir=tmp_path / "runs",
        tasks=board,
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        harness_factory=lambda _: harness,
    )


def _interrupt(tmp_path: Path, board: FakeTaskProvider, typed: str) -> str:
    """A run of `typed`, cancelled inside its session; returns its run id."""

    async def go() -> None:
        started = asyncio.Event()
        run = asyncio.create_task(_engine(tmp_path, board, hang=started).run(only_task=typed))
        await started.wait()
        run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run

    asyncio.run(go())
    [journal] = list_run_journals(tmp_path / "runs")
    return journal.run_id


@pytest.mark.parametrize("again", ["task-7", "TASK-7"])
@pytest.mark.parametrize("typed", ["task-7", "TASK-7"])
def test_dop_run_only_continues_a_run_in_either_spelling(tmp_path: Path, typed: str, again: str) -> None:
    board = _board()
    run_id = _interrupt(tmp_path, board, typed)

    outcome = asyncio.run(_engine(tmp_path, board).run(only_task=again))

    assert outcome.ok and outcome.resumed and outcome.run_id == run_id


def test_dop_resume_continues_a_run_started_with_another_spelling(tmp_path: Path) -> None:
    board = _board()
    run_id = _interrupt(tmp_path, board, "task-7")

    result = asyncio.run(Scheduler(_engine(tmp_path, board), tasks=board, pick_new=False).run())

    [unit] = result.units
    assert (unit.unit_id, unit.run_id, unit.ok) == ("TASK-7", run_id, True)


def test_lane_journal_and_board_name_the_id_as_the_board_spells_it(tmp_path: Path) -> None:
    board = _board()
    outcome = asyncio.run(_engine(tmp_path, board).run(only_task="task-7"))

    assert outcome.ok, outcome.error
    starts = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, RunStartedEvent)]
    assert [e.only_task for e in starts] == ["TASK-7"]
    assert (tmp_path / "ws" / "lane-TASK-7").is_dir()
    assert {u[0] for u in board.status_updates} == {"TASK-7"}


@pytest.mark.parametrize("typed", ["task-7", "TASK-7"])
@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_of_one_unit_takes_either_spelling(tmp_path: Path, typed: str) -> None:
    board = _board()
    engine = _engine(
        tmp_path,
        board,
        scheduler={"land": "land"},
        modules={
            "impl": {"type": "agent", "prompt": "impl {{task.id}}"},
            "gate": {"type": "exec", "cmd": "true"},
        },
        flows={
            "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "impl"}],
            "land": [{"use": "gate"}],
        },
    )

    outcome = asyncio.run(engine.run_wave(only_task=typed))

    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    [start] = [e for e in events if isinstance(e, RunStartedEvent)]
    assert start.wave_only == "TASK-7"
    assert start.wave_units == ["TASK-7"]


def test_a_run_of_an_id_the_board_does_not_know_leaves_no_run_or_lane(tmp_path: Path) -> None:
    with pytest.raises(KeyError, match="(?i)task-8"):
        asyncio.run(_engine(tmp_path, _board()).run(only_task="task-8"))

    assert not list_run_journals(tmp_path / "runs")
    assert not (tmp_path / "ws" / "lane-task-8").exists()


def test_a_board_that_compares_ids_exactly_refuses_another_spelling(tmp_path: Path) -> None:
    board = FakeTaskProvider([{"id": "TASK-7", "title": "a", "status": "ready"}])
    with pytest.raises(KeyError, match="task-7"):
        asyncio.run(_engine(tmp_path, board).run(only_task="task-7"))

    assert not list_run_journals(tmp_path / "runs")


# ------------------------------------------------------------------ dop reset


def _backlog_workflow(tmp_path: Path) -> Path:
    tasks = tmp_path / "board" / "backlog" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "task-7 - a.md").write_text("---\nid: TASK-7\ntitle: a\nstatus: To Do\n---\n", encoding="utf-8")
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "tasks": {"provider": "backlog-md", "options": {"board": "board"}},
                "modules": {"gate": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "gate"}]},
            }
        ),
        encoding="utf-8",
    )
    return wf


def _reset(tmp_path: Path, task_id: str, wf: Path) -> Any:
    args = ["reset", task_id, "-w", str(wf), "--runs-dir", str(tmp_path / "runs")]
    return CliRunner().invoke(app, args, env={"COLUMNS": "200"})


@pytest.mark.parametrize("typed", ["task-7", "TASK-7", "7"])
def test_dop_reset_journals_the_id_as_the_board_spells_it(tmp_path: Path, typed: str) -> None:
    res = _reset(tmp_path, typed, _backlog_workflow(tmp_path))

    assert res.exit_code == 0, res.output
    assert "TASK-7" in res.output
    assert list(open_resets(tmp_path / "runs")) == ["TASK-7"]


def test_dop_reset_refuses_an_id_the_board_does_not_know(tmp_path: Path) -> None:
    res = _reset(tmp_path, "task-8", _backlog_workflow(tmp_path))

    assert res.exit_code == 1
    assert "task-8" in res.output
    assert read_resets(tmp_path / "runs") == []


def test_dop_reset_without_a_board_records_the_id_as_typed(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {"name": "t", "modules": {"gate": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "gate"}]}}
        ),
        encoding="utf-8",
    )

    res = _reset(tmp_path, "anything", wf)

    assert res.exit_code == 0, res.output
    assert list(open_resets(tmp_path / "runs")) == ["anything"]


def _root_board_workflow(tmp_path: Path, tasks: dict[str, Any] | None) -> Path:
    """A repository with a board of each provider at its root and the workflow in `.dopflow/`."""
    repo = tmp_path / "repo"
    (repo / "backlog" / "tasks").mkdir(parents=True)
    (repo / "backlog" / "tasks" / "task-7 - a.md").write_text(
        "---\nid: TASK-7\ntitle: a\nstatus: To Do\n---\n", encoding="utf-8"
    )
    (repo / "tasks.yaml").write_text("tasks:\n- {id: TASK-7, title: a, status: ready}\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / ".dopflow").mkdir()
    wf = repo / ".dopflow" / "workflow.yaml"
    spec: dict[str, Any] = {"name": "t", "modules": {"gate": {"type": "exec", "cmd": "true"}}, "flows": {"build": [{"use": "gate"}]}}
    if tasks is not None:
        spec["tasks"] = tasks
    wf.write_text(yaml.safe_dump(spec), encoding="utf-8")
    return wf


@pytest.mark.parametrize("provider", ["backlog-md", "yaml"])
@pytest.mark.parametrize("typed", ["task-7", "NOPE-9"])
def test_dop_reset_refuses_when_the_board_of_the_named_provider_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, typed: str
) -> None:
    wf = _root_board_workflow(tmp_path, {"provider": provider})
    monkeypatch.chdir(wf.parent.parent / "src")

    res = _reset(tmp_path, typed, wf)

    assert res.exit_code == 1, res.output
    assert "no task board was found" in res.output
    assert read_resets(tmp_path / "runs") == []


@pytest.mark.parametrize(("provider", "typed"), [("backlog-md", "task-7"), ("yaml", "TASK-7")])
def test_dop_reset_finds_the_board_with_repo_from_a_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, typed: str
) -> None:
    wf = _root_board_workflow(tmp_path, {"provider": provider})
    monkeypatch.chdir(wf.parent.parent / "src")
    args = ["reset", typed, "-w", str(wf), "--repo", "..", "--runs-dir", str(tmp_path / "runs")]

    res = CliRunner().invoke(app, args, env={"COLUMNS": "200"})

    assert res.exit_code == 0, res.output
    assert list(open_resets(tmp_path / "runs")) == ["TASK-7"]


def test_dop_reset_finds_a_board_the_options_name_from_a_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf = _root_board_workflow(tmp_path, {"provider": "backlog-md", "options": {"board": ".."}})
    monkeypatch.chdir(wf.parent.parent / "src")

    res = _reset(tmp_path, "task-7", wf)

    assert res.exit_code == 0, res.output
    assert list(open_resets(tmp_path / "runs")) == ["TASK-7"]


@pytest.mark.parametrize("tasks", [None, {"conflict_rule": "none"}])
def test_dop_reset_without_a_named_provider_records_the_id_as_typed_when_no_board_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tasks: dict[str, Any] | None
) -> None:
    wf = _root_board_workflow(tmp_path, tasks)
    monkeypatch.chdir(wf.parent.parent / "src")

    res = _reset(tmp_path, "task-7", wf)

    assert res.exit_code == 0, res.output
    assert list(open_resets(tmp_path / "runs")) == ["task-7"]
