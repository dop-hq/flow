"""A pool starts the units heading the longest dependency chains first (`order: critical-path`) or in
board order (`order: board`); `dop run --order` overrides it for one wave run."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave import Execs, FakeHarness, _data, _engine, _events, _tasks, _wave
from test_wave_resume import HangingHarness, _interrupt
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import PoolOrderEvent, PoolStartedEvent, UnitRunStartedEvent
from dopflow.protocols import Task
from dopflow.rules import pool_start_order, unit_ranks
from dopflow.schema import WorkflowSpec

pytestmark = pytest.mark.usefixtures("pool_order")


def _board(tmp_path: Path) -> Any:
    def t(task_id: str, *deps: str) -> dict[str, Any]:
        return {"id": task_id, "dependencies": list(deps)}

    # three leaves stand first on the board; the chain C1 <- C2 <- C3 stands behind them
    return _tasks(
        tmp_path / "tasks.yaml", t("L1"), t("L2"), t("L3"), t("C1"), t("C2", "C1"), t("C3", "C2")
    )


def _workflow(order: str | None = None) -> WorkflowSpec:
    data = _data()
    if order is not None:
        data["flows"]["build"][1]["order"] = order
    return WorkflowSpec.model_validate(data)


def _starts(outcome: Any) -> list[str]:
    return [e.unit for e in _events(outcome.events_path) if isinstance(e, UnitRunStartedEvent)]


def test_critical_path_starts_the_head_of_the_longest_chain_before_leaves_that_stand_first(tmp_path: Path) -> None:
    outcome = _wave(_engine(_workflow(), tmp_path, _board(tmp_path), FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    assert _starts(outcome)[:2] == ["C1", "L1"]  # rank 3 first; the tie of the leaves goes to board order
    pool = next(e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent))
    assert (pool.order, pool.order_source) == ("critical-path", "workflow")


@pytest.mark.order_free
def test_ties_go_to_more_dependants_then_board_order() -> None:
    def t(i: str, *deps: str) -> Task:
        return Task(id=i, title=i, dependencies=list(deps))

    units = {
        "A": [t("A")],
        "B": [t("B")],  # rank 2, one dependant
        "C": [t("C")],  # rank 2, two dependants
        "B1": [t("B1", "B")],
        "C1": [t("C1", "C")],
        "C2": [t("C2", "C")],
    }
    assert unit_ranks(units)["C"] == (2, 2) and unit_ranks(units)["B"] == (2, 1)
    assert pool_start_order(units, "critical-path") == ["C", "B", "A", "B1", "C1", "C2"]
    assert pool_start_order(units, "board") == list(units)


def test_board_order_starts_units_as_they_stand_on_the_board(tmp_path: Path) -> None:
    outcome = _wave(_engine(_workflow("board"), tmp_path, _board(tmp_path), FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    assert _starts(outcome)[:2] == ["L1", "L2"]


def test_a_high_ranked_unit_whose_paths_overlap_a_running_unit_waits(tmp_path: Path) -> None:
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "L1", "paths": ["src/a"]},
        {"id": "L2"},
        {"id": "C1", "paths": ["src/a"]},
        {"id": "C2", "dependencies": ["C1"]},
    )
    outcome = _wave(_engine(_workflow(), tmp_path, tasks, FakeHarness(), Execs()))
    assert outcome.ok, outcome.error
    assert _starts(outcome)[:2] == ["C1", "L2"]  # L1 waits for C1's paths; the next startable unit starts


def test_dop_run_order_overrides_the_workflow_and_the_journal_names_the_source(tmp_path: Path) -> None:
    engine = _engine(_workflow("critical-path"), tmp_path, _board(tmp_path), FakeHarness(), Execs())
    engine.order = "board"
    outcome = _wave(engine)
    assert _starts(outcome)[:2] == ["L1", "L2"]
    pool = next(e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent))
    assert (pool.order, pool.order_source) == ("board", "cli")


def test_a_resume_keeps_the_order_the_pool_started_with_unless_order_is_given_again(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]})
    wf = _workflow("critical-path")
    first = _engine(wf, tmp_path, tasks, HangingHarness(hang={"T-2"}), Execs())
    first.order = "board"
    run_id = _interrupt(first, hung="T-2", ended=("T-1",))

    def pool_orders() -> list[Any]:
        return [e for e in _events(tmp_path / "runs" / run_id / "events.jsonl") if isinstance(e, PoolOrderEvent)]

    kept = _engine(wf, tmp_path, tasks, FakeHarness(), Execs())
    outcome = _wave(kept)
    assert outcome.ok, outcome.error
    assert pool_orders() == []  # no --order: the journaled `board` stays in effect

    tasks = _tasks(tmp_path / "tasks2.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]})
    again = _engine(wf, tmp_path / "x", tasks, HangingHarness(hang={"T-2"}), Execs())
    run_id = _interrupt(again, hung="T-2", ended=("T-1",))
    changed = _engine(wf, tmp_path / "x", tasks, FakeHarness(), Execs())
    changed.order = "board"
    assert _wave(changed).ok
    (event,) = [e for e in _events(tmp_path / "x" / "runs" / run_id / "events.jsonl") if isinstance(e, PoolOrderEvent)]
    assert (event.order, event.order_source) == ("board", "cli")


@pytest.mark.order_free
def test_validate_refuses_an_unknown_order(tmp_path: Path) -> None:
    data = _data()
    data["flows"]["build"][1]["order"] = "random"
    path = tmp_path / "wf.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(path)])
    assert res.exit_code == 1, res.output
    assert "order" in res.output


@pytest.mark.order_free
def test_plan_shows_the_pool_start_order_with_each_rank(tmp_path: Path) -> None:
    path = tmp_path / "wave.yaml"
    path.write_text(yaml.safe_dump(_data()), encoding="utf-8")
    _board(tmp_path)
    res = CliRunner().invoke(
        app, ["plan", str(path), "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--harness", "claude"]
    )
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "start order: critical-path (workflow): C1 (rank 3, 2 dependants), C2 (rank 2, 1 dependants)" in out
    board = CliRunner().invoke(
        app,
        ["plan", str(path), "--order", "board", "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--harness", "claude"],
    )
    assert "board (--order): L1 (rank 1" in " ".join(board.output.split())


@pytest.mark.order_free
def test_order_is_refused_without_a_pool(tmp_path: Path) -> None:
    flat = {
        "name": "flat",
        "entry": "main",
        "modules": {"x": {"type": "exec", "cmd": "true"}},
        "flows": {"main": [{"use": "x"}]},
    }
    path = tmp_path / "flat.yaml"
    path.write_text(yaml.safe_dump(flat), encoding="utf-8")
    res = CliRunner().invoke(app, ["run", str(path), "--order", "board"])
    assert res.exit_code == 1
    assert "wave run" in " ".join(res.output.split())


@pytest.mark.order_free
@pytest.mark.parametrize("command", ["run", "resume"])
def test_a_detached_wave_run_passes_order_to_the_process_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    path = tmp_path / "wave.yaml"
    path.write_text(yaml.safe_dump(_data()), encoding="utf-8")
    _board(tmp_path)
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    res = CliRunner().invoke(
        app,
        [command, str(path), "--detach", "--order", "board", "--tasks", str(tmp_path / "tasks.yaml"),
         "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"), "--harness", "claude"],
    )
    assert res.exit_code == 0, res.output
    assert argvs and argvs[0][argvs[0].index("--order") + 1] == "board"
