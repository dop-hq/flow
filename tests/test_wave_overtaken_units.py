"""`dop resume` of a wave whose unit a later run of the same workflow file completed."""

import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_wave_lane_gone import VanishingLanes
from test_workflow_extends import (
    _events_of,
    _layout,
    _pool_doc,
    _run_of,
    _runs,
    _single_doc,
    _unwrapped,
    _write,
    _write_tasks,
)
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine
from dopflow.journal import (
    EventJournal,
    KeptLaneGoneEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    kept_lane_tasks,
    run_hold,
    unended_landed_tasks,
    unit_run_finish,
)
from dopflow.wave_commands import WaveRefreshCommand, append_wave_command

runner = CliRunner()


def _doc(tmp_path: Path, **lanes: Any) -> dict[str, Any]:
    """`_pool_doc` with the keys `lanes` on its pool step."""
    doc = _pool_doc(tmp_path)
    doc["flows"]["build"][1].update(lanes)
    return doc


def _unit_run(tmp_path: Path, unit: str) -> str:
    (run_id,) = _run_of(tmp_path, unit)
    return run_id


def _complete_outside(tmp_path: Path, base: Path, args: list[str], *tasks: str) -> list[str]:
    """Replace the base by a workflow without a pool and complete `tasks` in later runs of the
    file; the ids of those runs. A person then sets the tasks ready again, so the intake admits
    them and only the later runs keep the wave from running them."""
    single = _single_doc(tmp_path)
    single["tasks"] = {"provider": "yaml"}
    single["modules"]["inside"] = {"type": "exec", "cmd": "true"}
    _write(base, single)
    done: list[str] = []
    for task in tasks:
        _set_ready(tmp_path)
        before = set(_runs(tmp_path))
        result = runner.invoke(app, ["run", *args, "--only", task])
        assert result.exit_code == 0, result.output
        (new,) = set(_runs(tmp_path)) - before
        assert _runs(tmp_path)[new] == "completed", result.output
        done.append(new.split("@")[1])
    _set_ready(tmp_path)
    return done


def _set_ready(tmp_path: Path) -> None:
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["status"] = "ready"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")


def _set_status(tmp_path: Path, task_id: str, status: str) -> None:
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    next(t for t in tasks["tasks"] if t["id"] == task_id)["status"] = status
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")


def _statuses_on_board(tmp_path: Path) -> dict[str, str]:
    board = yaml.safe_load((tmp_path / "repo" / "tasks.yaml").read_text(encoding="utf-8"))
    return {t["id"]: t["status"] for t in board["tasks"]}


def _ends(tmp_path: Path, wave: str) -> dict[str, dict[str, Any]]:
    """How each unit of the wave run `wave` ended, as its journal records it."""
    events = [json.loads(line) for line in _events_of(tmp_path, wave).splitlines()]
    return {e["unit"]: e for e in events if e["event"] == "unit_run_ended"}


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("intake", ["fixed", "live"])
def test_dop_resume_leaves_out_an_interrupted_unit_run_a_later_run_completed(tmp_path: Path, intake: str) -> None:
    base, _child, args = _layout(tmp_path, _doc(tmp_path, intake=intake), "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # both unit runs park
    (wave,) = _run_of(tmp_path, "wave")
    unit_run, other = _unit_run(tmp_path, "T-1"), _unit_run(tmp_path, "T-2")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, unit_run)
    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    assert hold is not None and (hold.run_id, hold.overtaken) == (later, True)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert _run_of(tmp_path, "T-1") == [unit_run, later], result.output
    assert EventJournal(tmp_path / "runs" / other).reconstruct().status == "completed", result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    ends = _ends(tmp_path, wave)
    assert (ends["T-1"]["status"], ends["T-1"]["landed"], ends["T-1"]["run_id"]) == ("not_started", False, unit_run)
    assert ends["T-2"]["landed"] is True
    output = _unwrapped(result.output)
    assert _unwrapped(f"run {later} completed T-1") in output, result.output
    assert _unwrapped(f"dop close {unit_run}") in output, result.output

    again = runner.invoke(app, ["resume", *args])  # the wave is over, the unit run stays open

    assert _events_of(tmp_path, unit_run) == before, again.output
    assert _unwrapped(f"dop close {unit_run}") in _unwrapped(again.output), again.output
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output
    quiet = runner.invoke(app, ["resume", *args])
    assert unit_run not in quiet.output, quiet.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_wave_parked_again_keeps_the_overtaken_unit_left_out(tmp_path: Path) -> None:
    doc = _doc(tmp_path, intake="live")
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 && exit 75; test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run, other = _unit_run(tmp_path, "T-1"), _unit_run(tmp_path, "T-2")
    _complete_outside(tmp_path, base, args, "T-1")
    before = _events_of(tmp_path, unit_run)
    runner.invoke(app, ["resume", *args])  # T-2 parks again, so does the wave
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert EventJournal(tmp_path / "runs" / other).reconstruct().status == "completed", result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert len(_run_of(tmp_path, "T-1")) == 2, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("pool_ended", [False, True], ids=["pool_continued", "pool_restored"])
def test_a_wave_parked_again_no_longer_advises_to_close_a_unit_run_that_is_closed(
    tmp_path: Path, pool_ended: bool
) -> None:
    doc = _doc(tmp_path, intake="live")
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 && exit 75; test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    if pool_ended:  # the wave parks after its pool, which a resume then only reads again
        doc["modules"]["inside"]["cmd"] = f"test {{{{task.id}}}} = T-1 && test ! -e {tmp_path}/inside && exit 75; true"
        doc["modules"]["after"] = {"type": "exec", "cmd": f"test -e {tmp_path}/after || exit 75", "park_on_exit": 75}
        doc["flows"]["build"].append({"use": "after"})
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    unit_run = _unit_run(tmp_path, "T-1")
    _complete_outside(tmp_path, base, args, "T-1")
    parked = runner.invoke(app, ["resume", *args])  # the wave parks again
    assert _unwrapped(f"dop close {unit_run}") in _unwrapped(parked.output), parked.output
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output
    (tmp_path / "inside").touch()
    (tmp_path / "after").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    output = _unwrapped(result.output)
    assert _unwrapped(f"unit run {unit_run} is not continued") in output, result.output
    assert _unwrapped(f"dop close {unit_run}") not in output, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_starts_no_unit_of_a_pool_not_yet_started_that_a_later_run_completed(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _doc(tmp_path), "T-1", "T-2")
    runner.invoke(app, ["run", *args])  # parks before the pool
    (wave,) = _run_of(tmp_path, "wave")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "before").touch()
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _run_of(tmp_path, "T-1") == [later], result.output
    assert EventJournal(tmp_path / "runs" / _unit_run(tmp_path, "T-2")).reconstruct().status == "completed"
    ends = _ends(tmp_path, wave)
    assert (ends["T-1"]["status"], ends["T-1"].get("run_id")) == ("not_started", None)
    assert _unwrapped(f"run {later} completed T-1") in _unwrapped(result.output), result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_starts_no_waiting_unit_that_a_later_run_completed(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _doc(tmp_path), "T-1", "T-2")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"][0]["dependencies"] = ["T-2"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-2 parks, T-1 waits for it
    (wave,) = _run_of(tmp_path, "wave")
    assert _run_of(tmp_path, "T-1") == []
    del tasks["tasks"][0]["dependencies"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _run_of(tmp_path, "T-1") == [later], result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _ends(tmp_path, wave)["T-2"]["landed"] is True


def _grouped(tmp_path: Path, doc: dict[str, Any]) -> tuple[Path, list[str]]:
    """`T-1` and `T-2` as the one unit `P` of the wave of `doc`."""
    doc["units"] = {"by": "parent"}
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    return base, args


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_leaves_out_a_grouped_unit_once_later_runs_completed_all_its_tasks(tmp_path: Path) -> None:
    base, args = _grouped(tmp_path, _doc(tmp_path))
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    first, second = _complete_outside(tmp_path, base, args, "T-1", "T-2")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, unit_run)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    output = _unwrapped(result.output)
    assert _unwrapped(f"run {first} completed T-1") in output, result.output
    assert _unwrapped(f"run {second} completed T-2") in output, result.output
    assert _unwrapped(f"dop close {unit_run}") in output, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_runs_a_grouped_unit_with_a_task_left_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    base, args = _grouped(tmp_path, _doc(tmp_path))
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "inside").touch()
    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True) is None

    with caplog.at_level(logging.WARNING, logger="dopflow"):
        result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    state = EventJournal(tmp_path / "runs" / unit_run).reconstruct()
    assert (state.status, state.passed_tasks) == ("completed", ["T-1", "T-2"]), result.output
    assert _ends(tmp_path, wave)["P"]["landed"] is True
    assert f"run {later} completed T-1" in caplog.text


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_dop_resume_lands_what_a_left_out_unit_run_had_landed(tmp_path: Path) -> None:
    doc = _doc(tmp_path, land_per="task")
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 || test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    base, args = _grouped(tmp_path, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().passed_tasks == ["T-1"]
    _complete_outside(tmp_path, base, args, "T-2")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, unit_run)

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert _ends(tmp_path, wave)["P"]["landed_tasks"] == ["T-1"]
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output
    board = yaml.safe_load((tmp_path / "repo" / "tasks.yaml").read_text(encoding="utf-8"))
    assert {t["id"]: t["status"] for t in board["tasks"]}["T-1"] == "done", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_left_out_unit_run_holds_no_later_run_of_its_task(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _doc(tmp_path), "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    unit_run = _unit_run(tmp_path, "T-1")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["inside"] = {"type": "exec", "cmd": f"test -e {tmp_path}/again || exit 75", "park_on_exit": 75}
    _write(base, doc)
    runner.invoke(app, ["run", *args, "--only", "T-1"])
    newest = _run_of(tmp_path, "T-1")[-1]
    assert newest not in (unit_run, later)

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / newest), resume=True)

    assert hold is None


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_unit_the_wave_took_in_after_the_later_run_is_not_left_out(tmp_path: Path) -> None:
    base, _child, args = _layout(tmp_path, _doc(tmp_path, intake="live"), "T-1", "T-2")
    board = tmp_path / "repo" / "tasks.yaml"
    board.write_text(
        yaml.safe_dump({"tasks": [{"id": "T-1", "title": "1", "status": "blocked"}, {"id": "T-2", "title": "2", "status": "ready"}]}),
        encoding="utf-8",
    )
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the wave holds T-2 alone
    (wave,) = _run_of(tmp_path, "wave")
    _complete_outside(tmp_path, base, args, "T-1")
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"][0]["dependencies"] = ["T-2"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    runner.invoke(app, ["resume", *args])  # takes the reopened T-1 in, which waits for T-2
    assert "pool_unit_added" in _events_of(tmp_path, wave)
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _ends(tmp_path, wave)["T-1"]["landed"] is True, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_what_a_left_out_unit_run_landed_is_not_run_again_outside_the_wave(tmp_path: Path) -> None:
    single = _single_doc(tmp_path)
    single["tasks"]["transitions"] = {}
    base, _child, args = _layout(tmp_path, single, "T-1", "T-2")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    runner.invoke(app, ["run", *args, "--only", "T-1"])  # parks outside any wave
    outside = _unit_run(tmp_path, "T-1")
    _set_ready(tmp_path)
    doc = _doc(tmp_path, land_per="task")
    doc["units"] = {"by": "parent"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 || test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    _write(base, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the unit run lands T-1 on the wave lane, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _complete_outside(tmp_path, base, args, "T-2")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, outside)
    # the unit run is left out, but what it landed is held until the wave lands it
    assert run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True) is not None
    held = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / outside), resume=True)
    assert held is not None and (held.run_id, held.overtaken) == (wave, False)

    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _events_of(tmp_path, outside) == before, result.output
    output = _unwrapped(result.output)
    assert _unwrapped(f"run {unit_run} completed T-1 after it") in output, result.output
    assert _unwrapped(f"dop close {outside}") in output, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_left_out_unit_run_of_one_task_stays_named_after_its_unit_takes_another(tmp_path: Path) -> None:
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    base, _child, args = _layout(tmp_path, doc, "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    board.write_text(
        yaml.safe_dump({"tasks": [{"id": "T-1", "title": "1", "status": "ready", "parent_id": "P"}]}),
        encoding="utf-8",
    )
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    board.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "T-1", "title": "1", "status": "done", "parent_id": "P"},
                    {"id": "T-3", "title": "3", "status": "ready", "parent_id": "P"},
                ]
            }
        ),
        encoding="utf-8",
    )
    append_wave_command(tmp_path / "runs" / wave, WaveRefreshCommand(node_id="build/lanes"))
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert len(_run_of(tmp_path, "P")) == 2, result.output  # the refreshed unit ran T-3
    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    assert hold is not None and (hold.run_id, hold.note) == (later, f"run {later} completed T-1"), result.output
    again = runner.invoke(app, ["resume", *args])
    assert _unwrapped(f"dop close {unit_run}") in _unwrapped(again.output), again.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_closing_the_overtaken_unit_run_named_by_a_resume_stopped_before_its_pool_fails_no_task(
    tmp_path: Path,
) -> None:
    doc = _doc(tmp_path)
    doc["resume"] = {"on_change": "stop"}
    policy = tmp_path / "repo" / "policy.yaml"
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2")
    policy.write_text("{}\n", encoding="utf-8")
    args = [*args, "--policy", str(policy)]
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # both unit runs park
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "T-1")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-1", "done")
    (tmp_path / "inside").touch()
    policy.write_text("locks: {base: 1}\n", encoding="utf-8")

    stopped = runner.invoke(app, ["resume", *args])

    assert stopped.exit_code == 1, stopped.output
    assert "unit_run_ended" not in _events_of(tmp_path, wave)
    assert _unwrapped(f"dop close {unit_run}") in _unwrapped(stopped.output), stopped.output
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output

    result = runner.invoke(app, ["resume", *args, "--accept-changes"])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    end = _ends(tmp_path, wave)["T-1"]
    assert (end["status"], end["landed"], end["run_id"]) == ("not_started", False, unit_run)
    assert f"run {later} completed T-1" in end["error"]
    assert "dop close" not in end["error"]
    assert _statuses_on_board(tmp_path)["T-1"] == "done", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_overtaken_unit_run_still_lands_what_it_had_landed(tmp_path: Path) -> None:
    doc = _doc(tmp_path, land_per="task")
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 || test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    base, args = _grouped(tmp_path, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _complete_outside(tmp_path, base, args, "T-2")
    _set_status(tmp_path, "T-2", "done")
    (tmp_path / "inside").touch()
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    end = _ends(tmp_path, wave)["P"]
    assert (end["status"], end["landed_tasks"]) == ("not_started", ["T-1"])
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-2": "done"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_that_no_later_run_overtook_ends_closed_with_failure(tmp_path: Path) -> None:
    _base, _child, args = _layout(tmp_path, _doc(tmp_path), "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "T-1")
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert _ends(tmp_path, wave)["T-1"]["status"] == "closed", result.output
    assert _statuses_on_board(tmp_path)["T-1"] == "blocked", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_failure_of_a_closed_grouped_unit_run_goes_to_no_task_a_later_run_completed(tmp_path: Path) -> None:
    base, args = _grouped(tmp_path, _doc(tmp_path))
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-1", "done")
    (tmp_path / "inside").touch()
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output

    result = runner.invoke(app, ["resume", *args])

    assert _ends(tmp_path, wave)["P"]["status"] == "closed", result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-2": "blocked"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("land", [True, False])
def test_a_later_wave_leaves_what_a_left_out_unit_run_landed_alone(tmp_path: Path, land: bool) -> None:
    doc = _doc(tmp_path, land_per="task")
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} != T-2 || test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    base, args = _grouped(tmp_path, doc)
    wave_doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-1 lands on the wave lane, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _complete_outside(tmp_path, base, args, "T-2")
    (tmp_path / "inside").touch()
    result = runner.invoke(app, ["resume", *args, *([] if land else ["--no-land"])])
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == "interrupted", result.output
    assert kept_lane_tasks(tmp_path / "runs") == ({} if land else {"P": ["T-1"]})
    board = tmp_path / "repo" / "tasks.yaml"
    board.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "T-1", "title": "1", "status": "blocked", "parent_id": "P"},
                    {"id": "T-3", "title": "3", "status": "ready", "parent_id": "P"},
                ]
            }
        ),
        encoding="utf-8",
    )
    _write(base, wave_doc)

    result = runner.invoke(app, ["run", *args])

    assert result.exit_code == 0, result.output
    later = _run_of(tmp_path, "P")[-1]
    assert later != unit_run
    carried = ["T-3"] if land else ["T-3", "T-1"]  # without a landing, T-1 is still the lane's to land
    assert EventJournal(tmp_path / "runs" / later).reconstruct().landed_tasks == carried, result.output
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))["tasks"]
    assert {t["id"]: t["status"] for t in tasks} == {"T-1": "blocked" if land else "done", "T-3": "done"}, result.output


def _kept_mate(tmp_path: Path) -> tuple[Path, list[str]]:
    """Unit `P` of `T-0` and `T-1` after a first wave: `T-0` passed and sits unlanded on the kept
    lane in review, `T-1` failed and is ready again, and its next unit run parks until `inside`
    exists."""
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-0 || test -e {tmp_path}/inside && exit 0; "
        f"test -e {tmp_path}/park && exit 75; exit 1",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, doc, "T-0", "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}
    assert _statuses_on_board(tmp_path) == {"T-0": "in_review", "T-1": "blocked"}
    _set_status(tmp_path, "T-1", "ready")
    (tmp_path / "park").touch()
    return base, args


def _complete_the_mate_outside(tmp_path: Path, base: Path, args: list[str]) -> str:
    """Complete `T-1` in a later run of the file, leaving `T-0` in review; that run's id."""
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-0", "in_review")
    return later


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("started", [True, False], ids=["interrupted_unit_run", "unit_not_started"])
def test_dop_resume_runs_a_unit_whose_kept_lane_holds_an_unlanded_task(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, started: bool
) -> None:
    base, args = _kept_mate(tmp_path)
    if not started:
        (tmp_path / "before").unlink()
    runner.invoke(app, ["run", *args])  # parks in the unit run, or before the pool
    wave = _run_of(tmp_path, "wave")[-1]
    unit_runs = _run_of(tmp_path, "P")
    later = _complete_the_mate_outside(tmp_path, base, args)
    (tmp_path / "before").touch()
    (tmp_path / "inside").touch()
    if started:
        journal = EventJournal(tmp_path / "runs" / unit_runs[-1])
        assert run_hold(tmp_path / "runs", journal, resume=True) is None

    with caplog.at_level(logging.WARNING, logger="dopflow"):
        result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _ends(tmp_path, wave)["P"]["landed"] is True, result.output
    assert "T-0" in _ends(tmp_path, wave)["P"]["landed_tasks"]
    assert _statuses_on_board(tmp_path)["T-0"] == "done", result.output
    assert kept_lane_tasks(tmp_path / "runs") == {}
    assert f"run {later} completed T-1: T-0 not completed" in caplog.text


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("started", [True, False], ids=["interrupted_unit_run", "unit_not_started"])
def test_a_left_out_unit_claims_no_time_of_the_run_that_completed_a_kept_task(tmp_path: Path, started: bool) -> None:
    base, args = _kept_mate(tmp_path)
    pooled = base.read_text(encoding="utf-8")
    (tmp_path / "park").unlink()
    (first,) = _complete_outside(tmp_path, base, args, "T-0")  # before the wave starts
    _write(base, pooled)
    _set_status(tmp_path, "T-0", "done")
    (tmp_path / "park").touch()
    if not started:
        (tmp_path / "before").unlink()
    runner.invoke(app, ["run", *args])
    _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "before").touch()
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    output = _unwrapped(result.output)
    assert _unwrapped(f"run {first} completed T-0") in output, result.output
    for claim in ("after the wave run started", "after it"):
        assert _unwrapped(claim) not in output, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_waiting_run_of_a_kept_task_waits_for_the_wave_whose_open_task_was_completed(tmp_path: Path) -> None:
    base, args = _kept_mate(tmp_path)
    runner.invoke(app, ["run", *args])
    wave = _run_of(tmp_path, "wave")[-1]
    _complete_the_mate_outside(tmp_path, base, args)
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["modules"]["inside"] = {"type": "exec", "cmd": "exit 75", "park_on_exit": 75}
    _write(base, doc)
    _set_status(tmp_path, "T-0", "ready")
    runner.invoke(app, ["run", *args, "--only", "T-0"])
    waiting = _run_of(tmp_path, "T-0")[-1]

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / waiting), resume=True)

    assert hold is not None and (hold.run_id, hold.overtaken) == (wave, False)


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_whose_open_task_was_completed_fails_no_task_of_a_kept_lane(tmp_path: Path) -> None:
    base, args = _kept_mate(tmp_path)
    runner.invoke(app, ["run", *args])
    wave = _run_of(tmp_path, "wave")[-1]
    unit_run = _run_of(tmp_path, "P")[-1]
    _complete_the_mate_outside(tmp_path, base, args)
    _set_status(tmp_path, "T-1", "done")
    closed = runner.invoke(app, ["close", unit_run, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _ends(tmp_path, wave)["P"]["status"] == "not_started", result.output
    assert _statuses_on_board(tmp_path) == {"T-0": "in_review", "T-1": "done"}, result.output
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("started", [True, False], ids=["interrupted_unit_run", "unit_not_started"])
def test_a_kept_task_completed_since_its_pass_is_not_left_to_the_unit(tmp_path: Path, started: bool) -> None:
    base, args = _kept_mate(tmp_path)
    pooled = base.read_text(encoding="utf-8")
    (tmp_path / "park").unlink()
    (first,) = _complete_outside(tmp_path, base, args, "T-0")  # before the next wave starts
    _write(base, pooled)
    _set_status(tmp_path, "T-0", "done")
    (tmp_path / "park").touch()
    if not started:
        (tmp_path / "before").unlink()
    runner.invoke(app, ["run", *args])
    wave = _run_of(tmp_path, "wave")[-1]
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "before").touch()
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert _ends(tmp_path, wave)["P"]["status"] == "not_started", result.output
    output = _unwrapped(result.output)
    assert _unwrapped(f"run {first} completed T-0") in output, result.output
    assert _unwrapped(f"run {later} completed T-1") in output, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_later_pass_on_the_kept_lane_keeps_an_overtaken_unit_run_of_an_ended_wave_overtaken(tmp_path: Path) -> None:
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 && {{ test -e {tmp_path}/inside || exit 75; }}; test {{{{task.id}}}} != T-3",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, doc, "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    _write_tasks(board, {"id": "T-1", "parent_id": "P"})
    pooled = base.read_text(encoding="utf-8")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the unit run of P parks
    unit_run = _unit_run(tmp_path, "P")
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    runner.invoke(app, ["resume", *args])  # leaves P out, the wave completes
    _write(base, pooled)
    _write_tasks(
        board,
        {"id": "T-1", "parent_id": "P", "status": "done"},
        {"id": "T-2", "parent_id": "P"},
        {"id": "T-3", "parent_id": "P"},
    )
    runner.invoke(app, ["run", *args])  # T-2 passes, T-3 fails
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-2"]}

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    result = runner.invoke(app, ["resume", *args])

    assert hold is not None and (hold.run_id, hold.overtaken) == (later, True)
    assert _unwrapped(f"dop close {unit_run}") in _unwrapped(result.output), result.output


@pytest.mark.usefixtures("pool_order")
def test_dop_resume_starts_no_waiting_unit_whose_other_tasks_reached_the_wave_lane(tmp_path: Path) -> None:
    doc = _doc(tmp_path, land_per="task", concurrency=2)
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-1 && exit 0; test {{{{task.id}}}} = T-2 && exit 1; "
        f"test -e {tmp_path}/inside || exit 75",
        "park_on_exit": 75,
    }
    doc["units"] = {"by": "parent"}
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2", "T-3")
    board = tmp_path / "repo" / "tasks.yaml"
    _write_tasks(board, {"id": "T-1", "parent_id": "P"}, {"id": "T-2", "parent_id": "P"}, {"id": "T-3"})
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # P lands T-1 and fails at T-2, T-3 parks
    (wave,) = _run_of(tmp_path, "wave")
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"][0]["status"] = "ready"  # admitted again, though it is on the wave lane
    tasks["tasks"][1].update(status="ready", dependencies=["T-3"])
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    append_wave_command(tmp_path / "runs" / wave, WaveRefreshCommand(node_id="build/lanes"))
    runner.invoke(app, ["resume", *args])  # takes P back, which waits for T-3
    assert len(_run_of(tmp_path, "P")) == 1
    (added,) = (json.loads(line) for line in _events_of(tmp_path, wave).splitlines() if "pool_unit_added" in line)
    assert added["unit_tasks"] == ["T-1", "T-2"]
    del tasks["tasks"][1]["dependencies"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    (later,) = _complete_outside(tmp_path, base, args, "T-2")
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert len(_run_of(tmp_path, "P")) == 1, result.output  # the later run of T-2 alone
    end = _ends(tmp_path, wave)["P"]
    assert (end["status"], end.get("run_id")) == ("not_started", None), result.output
    assert f"run {later} completed T-2" in end["error"]


_DRIVER = """
import fcntl, json, os, pathlib, sys, time
import yaml

root, task = pathlib.Path(sys.argv[1]), sys.argv[2]
inside = (root / "inside").exists()
if task == "T-1":
    sys.exit(1 if inside else 75)
if task != "T-2":
    sys.exit(0)
if not inside:
    sys.exit(75)
board = root / "repo" / "tasks.yaml"


def journaled(event, unit, **fields):
    for path in (root / "runs").glob("*/events.jsonl"):
        for line in path.read_text().splitlines(keepends=True):
            if not line.endswith(chr(10)):
                continue
            found = json.loads(line)
            if found["event"] == event and found.get("unit") == unit:
                if all(found.get(k) == v for k, v in fields.items()):
                    return True
    return False


def wait(reached):
    end = time.monotonic() + 60
    while not reached():
        assert time.monotonic() < end
        time.sleep(0.02)


def put(task_id, status):
    lock = os.open(board.parent, os.O_RDONLY)  # as the yaml provider locks its board
    fcntl.flock(lock, fcntl.LOCK_EX)
    tasks = yaml.safe_load(board.read_text())["tasks"]
    tasks = [t for t in tasks if t["id"] != task_id] + [{"id": task_id, "title": task_id, "status": status}]
    swap = board.with_suffix(".new")
    swap.write_text(yaml.safe_dump({"tasks": tasks}))
    swap.replace(board)
    os.close(lock)


# while T-2 keeps the pool running: the board lets T-1 go and admits it again, and each new task the
# pool takes in shows that it has read the board since
wait(lambda: journaled("unit_run_ended", "T-1", status="failed"))
put("T-3", "ready")
wait(lambda: journaled("pool_unit_added", "T-3"))
put("T-1", "ready")
put("T-4", "ready")
wait(lambda: journaled("pool_unit_added", "T-4"))
"""


@pytest.mark.usefixtures("pool_order")
def test_a_refreshed_unit_that_was_left_out_comes_back_by_itself_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init = StepEngine.__init__

    def quick_intake(self: StepEngine, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        self.intake_poll_s = 0.05

    monkeypatch.setattr(StepEngine, "__init__", quick_intake)
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    doc = _doc(tmp_path, intake="live", concurrency=4)
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"{sys.executable} {driver} {tmp_path} {{{{task.id}}}}",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, doc, "T-1", "T-2")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    _complete_outside(tmp_path, base, args, "T-1")  # the resume leaves T-1 out
    append_wave_command(tmp_path / "runs" / wave, WaveRefreshCommand(node_id="build/lanes"))
    (tmp_path / "inside").touch()

    result = runner.invoke(app, ["resume", *args])

    events = [json.loads(line) for line in _events_of(tmp_path, wave).splitlines()]
    taken = [e["source"] for e in events if e["event"] == "pool_unit_added" and e["unit"] == "T-1"]
    assert taken == ["refresh", "intake"], result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_task_the_split_left_out_does_not_keep_its_unit_from_being_left_out(tmp_path: Path) -> None:
    plan = {"packages": [{"tasks": ["T-1"]}], "left_out": [{"task": "T-2", "reason": "which API?"}]}
    doc = _doc(tmp_path, split="split")
    doc["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    doc["modules"]["split"] = {
        "type": "exec",
        "access": "read-only",
        "cmd": f"echo '{json.dumps({'unit.packages': plan})}'",
        "outputs": ["unit.packages"],
    }
    base, args = _grouped(tmp_path, doc)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the split leaves T-2 out, the package of T-1 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    assert [e.task for e in EventJournal(tmp_path / "runs" / unit_run).reconstruct().left_out] == ["T-2"]
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, unit_run)

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    result = runner.invoke(app, ["resume", *args])

    assert hold is not None and (hold.run_id, hold.overtaken) == (later, True)
    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert _ends(tmp_path, wave)["P"]["status"] == "not_started", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_kept_task_the_split_left_out_does_not_keep_its_unit_from_being_left_out(tmp_path: Path) -> None:
    base, args = _kept_mate(tmp_path)  # T-0 passed, unlanded on the kept lane of P
    plan = {"packages": [{"tasks": ["T-1"]}], "left_out": [{"task": "T-0", "reason": "which API?"}]}
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    doc["flows"]["build"][1]["split"] = "split"
    doc["tasks"]["transitions"]["parked"] = {"to": "blocked"}
    doc["modules"]["split"] = {
        "type": "exec",
        "access": "read-only",
        "cmd": f"echo '{json.dumps({'unit.packages': plan})}'",
        "outputs": ["unit.packages"],
    }
    _write(base, doc)
    _set_status(tmp_path, "T-0", "ready")
    runner.invoke(app, ["run", *args])  # the split leaves T-0 out, the package of T-1 parks
    wave = _run_of(tmp_path, "wave")[-1]
    unit_run = _run_of(tmp_path, "P")[-1]
    assert [e.task for e in EventJournal(tmp_path / "runs" / unit_run).reconstruct().left_out] == ["T-0"]
    (later,) = _complete_outside(tmp_path, base, args, "T-1")
    (tmp_path / "inside").touch()
    before = _events_of(tmp_path, unit_run)

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    result = runner.invoke(app, ["resume", *args])

    assert hold is not None and (hold.run_id, hold.overtaken) == (later, True)
    assert result.exit_code == 0, result.output
    assert _events_of(tmp_path, unit_run) == before, result.output
    assert _ends(tmp_path, wave)["P"]["status"] == "not_started", result.output


@pytest.mark.parametrize("case", ["awaiting", "unit_run_ended", "wave_over", "on_the_wave_lane"])
def test_kept_lane_tasks_count_only_while_the_wave_can_continue_the_unit_run(tmp_path: Path, case: str) -> None:
    wave_id, unit_id = "20261201-1000-aaaa", "20261201-1001-bbbb"
    wave = EventJournal(tmp_path / wave_id)
    wave.append(RunStartedEvent(run_id=wave_id, workflow="w", entry="build", wave_units=["P"]))
    if case == "unit_run_ended":
        wave.append(UnitRunEndedEvent(node_id="build/lanes", unit="P", run_id=unit_id, landed=False, status="failed"))
    if case == "wave_over":
        wave.append(RunCompletedEvent(run_id=wave_id, ok=True))
    if case == "on_the_wave_lane":  # an earlier unit run of this wave landed T-0 on its lane
        wave.append(
            UnitRunEndedEvent(
                node_id="build/lanes", unit="P", run_id="earlier", landed=False, status="failed", landed_tasks=["T-0"]
            )
        )
    unit = EventJournal(tmp_path / unit_id)
    unit.append(
        RunStartedEvent(run_id=unit_id, workflow="w", entry="build", wave_run=wave_id, only_task="P", unit_tasks=["T-1"])
    )

    finish = unit_run_finish(tmp_path, unit, wave.read_events(), kept=lambda: {"P": ["T-0"]})

    assert finish.left == (["T-1", "T-0"] if case == "awaiting" else ["T-1"])


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_change_only_a_left_out_unit_run_sees_does_not_stop_the_resume(tmp_path: Path) -> None:
    doc = _doc(tmp_path)
    doc["resume"] = {"on_change": "stop"}
    base, _child, args = _layout(tmp_path, doc, "T-1")
    policy = tmp_path / "repo" / "policy.yaml"
    args = [*args, "--policy", str(policy)]
    policy.write_text("{}\n", encoding="utf-8")
    runner.invoke(app, ["run", *args])  # the wave parks before its pool
    (wave,) = _run_of(tmp_path, "wave")
    (tmp_path / "before").touch()
    policy.write_text("locks: {base: 1}\n", encoding="utf-8")
    runner.invoke(app, ["resume", *args, "--accept-changes"])  # the unit run starts under this policy
    unit_run = _unit_run(tmp_path, "T-1")
    _complete_outside(tmp_path, base, args, "T-1")
    policy.write_text("{}\n", encoding="utf-8")  # as the wave started: only the unit run sees a change

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _ends(tmp_path, wave)["T-1"]["run_id"] == unit_run


def _closable(tmp_path: Path, cmd: str, *ids: str, others: tuple[str, ...] = ()) -> list[str]:
    """A `land_per: task` wave of the unit `P` of `ids`, and of the units `others`, each task with one
    criterion its pass meets; `cmd` is the unit flow's first step, which parks on exit 75. Returns the
    options of `dop run` and `resume`."""
    doc = _doc(tmp_path, land_per="task")
    doc["units"] = {"by": "parent"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {"type": "exec", "cmd": cmd, "park_on_exit": 75}
    doc["modules"]["verdict"] = {
        "type": "exec",
        "cmd": """printf '{"review.criteria": [{"task": "%s", "kind": "ac", "index": 1, "met": true}]}' {{task.id}}""",
        "outputs": ["review.criteria"],
    }
    doc["flows"]["unit"].append({"use": "verdict"})
    _base, _child, args = _layout(tmp_path, doc, *ids, *others)
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["criteria"] = [{"number": 1, "text": "works", "verifier": "agent"}]
        if task["id"] not in others:
            task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    (tmp_path / "before").touch()
    return args


def _close(tmp_path: Path, run_id: str) -> None:
    closed = runner.invoke(app, ["close", run_id, "--runs-dir", str(tmp_path / "runs")])
    assert closed.exit_code == 0, closed.output


def _transitions_of(tmp_path: Path, run_id: str, task_id: str) -> list[str]:
    events = [json.loads(line) for line in _events_of(tmp_path, run_id).splitlines()]
    return [e["task_event"] for e in events if e["event"] == "board_transition" and e["task_id"] == task_id]


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("others", [(), ("T-9",)], ids=["alone", "with another unit"])
def test_dop_resume_lands_what_a_closed_unit_run_had_landed(tmp_path: Path, others: tuple[str, ...]) -> None:
    args = _closable(tmp_path, "test {{task.id}} != T-2 || exit 75", "T-1", "T-2", others=others)
    runner.invoke(app, ["run", *args])  # T-1 lands on the wave lane, T-2 parks
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _close(tmp_path, unit_run)

    result = runner.invoke(app, ["resume", *args])

    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    end = _ends(tmp_path, wave)["P"]
    assert (end["status"], end["landed"], end["landed_tasks"]) == ("closed", False, ["T-1"]), result.output
    assert end["met_criteria"]["T-1"]["ac"] == [1], result.output
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output
    statuses = _statuses_on_board(tmp_path)
    assert statuses == {"T-1": "done", "T-2": "blocked", **{t: "done" for t in others}}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_brings_the_tasks_of_the_kept_lane_its_landing_carried(tmp_path: Path) -> None:
    cmd = (
        f"test {{{{task.id}}}} != T-2 || test -e {tmp_path}/two || exit 1; "
        "test {{task.id}} != T-3 || exit 75"
    )
    args = _closable(tmp_path, cmd, "T-1", "T-2", "T-3")
    _set_status(tmp_path, "T-3", "todo")
    runner.invoke(app, ["run", *args, "--no-land"])  # T-1 lands on the wave lane, T-2 fails
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}
    (tmp_path / "two").touch()
    _set_status(tmp_path, "T-2", "ready")
    _set_status(tmp_path, "T-3", "ready")
    before = set(_run_of(tmp_path, "wave"))
    runner.invoke(app, ["run", *args])  # T-2 lands, carrying T-1; T-3 parks
    (wave,) = set(_run_of(tmp_path, "wave")) - before
    unit_run = _run_of(tmp_path, "P")[-1]
    _close(tmp_path, unit_run)

    result = runner.invoke(app, ["resume", *args])

    end = _ends(tmp_path, wave)["P"]
    assert end["landed_tasks"] == ["T-2", "T-1"], result.output
    assert end["met_criteria"]["T-1"]["ac"] == [1], result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-2": "done", "T-3": "blocked"}, result.output
    assert kept_lane_tasks(tmp_path / "runs") == {}
    journal = EventJournal(tmp_path / "runs" / unit_run)
    assert unended_landed_tasks(tmp_path / "runs", journal, journal.reconstruct()) == ["T-2", "T-1"]


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_resumed_before_names_each_landed_task_once(tmp_path: Path) -> None:
    args = _closable(tmp_path, "test {{task.id}} != T-2 || exit 75", "T-1", "T-2")
    runner.invoke(app, ["run", *args])
    runner.invoke(app, ["resume", *args])
    runner.invoke(app, ["resume", *args])
    (wave,) = _run_of(tmp_path, "wave")
    _close(tmp_path, _unit_run(tmp_path, "P"))

    result = runner.invoke(app, ["resume", *args])

    assert _ends(tmp_path, wave)["P"]["landed_tasks"] == ["T-1"], result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_lands_what_it_had_landed_with_a_task_gone_from_the_board(tmp_path: Path) -> None:
    args = _closable(tmp_path, "test {{task.id}} != T-2 || exit 75", "T-1", "T-2")
    runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    _close(tmp_path, _unit_run(tmp_path, "P"))
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"] = [t for t in tasks["tasks"] if t["id"] != "T-2"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")

    result = runner.invoke(app, ["resume", *args])

    assert _ends(tmp_path, wave)["P"]["landed_tasks"] == ["T-1"], result.output
    assert "land_skipped" not in _events_of(tmp_path, wave), result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
@pytest.mark.parametrize("land_per", ["task", None], ids=["per-task", "default-end"])
def test_a_closed_unit_run_whose_passes_all_landed_gives_no_task_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, land_per: str | None
) -> None:
    args = _closable(tmp_path, "true", "T-1", "T-2")
    if land_per is None:
        base = tmp_path / "root" / "base.yaml"
        doc = yaml.safe_load(base.read_text(encoding="utf-8"))
        del doc["flows"]["build"][1]["land_per"]
        _write(base, doc)
    note = StepEngine._pass_residual_note

    def stop_after_the_last_pass(self: StepEngine, run: Any, journal: EventJournal) -> Any:
        if [m.id for m in run.members] == ["T-2"]:
            raise KeyboardInterrupt
        return note(self, run, journal)

    with monkeypatch.context() as patch:
        patch.setattr(StepEngine, "_pass_residual_note", stop_after_the_last_pass)
        runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    _close(tmp_path, _unit_run(tmp_path, "P"))

    result = runner.invoke(app, ["resume", *args])

    assert _ends(tmp_path, wave)["P"]["landed_tasks"] == ["T-1", "T-2"], result.output
    assert _transitions_of(tmp_path, wave, "T-2") == ["landed"], result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-2": "done"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_closed_unit_run_gives_no_criteria_of_an_earlier_pass_to_a_task_it_passed_again(tmp_path: Path) -> None:
    args = _closable(tmp_path, f"test {{{{task.id}}}} != T-2 || test -e {tmp_path}/again || exit 1; test {{{{task.id}}}} != T-2 || exit 75", "T-1", "T-2")
    base = tmp_path / "root" / "base.yaml"
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    met = f"$(test -e {tmp_path}/again && echo false || echo true)"
    doc["modules"]["verdict"]["cmd"] = doc["modules"]["verdict"]["cmd"].replace('"met": true', '"met": %s').replace(
        "{{task.id}}", f'{{{{task.id}}}} "{met}"'
    )
    _write(base, doc)
    runner.invoke(app, ["run", *args, "--no-land"])  # T-1 meets its criterion and lands, T-2 fails
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}
    (tmp_path / "again").touch()
    _set_ready(tmp_path)
    before = set(_run_of(tmp_path, "wave"))
    runner.invoke(app, ["run", *args])  # T-1 passes again, meeting nothing, and lands; T-2 parks
    (wave,) = set(_run_of(tmp_path, "wave")) - before
    _close(tmp_path, _run_of(tmp_path, "P")[-1])

    result = runner.invoke(app, ["resume", *args])

    end = _ends(tmp_path, wave)["P"]
    assert end["landed_tasks"] == ["T-1"], result.output
    assert "T-1" not in end.get("met_criteria", {}), result.output
    assert _statuses_on_board(tmp_path)["T-1"] != "done", result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_completed_unit_run_the_wave_had_not_ended_lands_every_task_with_one_gone_from_the_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _closable(tmp_path, "true", "T-1", "T-2", "T-3")
    base = tmp_path / "root" / "base.yaml"
    doc = yaml.safe_load(base.read_text(encoding="utf-8"))
    del doc["flows"]["build"][1]["land_per"]  # the unit lands once, after its last pass
    _write(base, doc)
    unit_run_of = StepEngine._unit_run

    async def stop_after_the_unit_run(self: StepEngine, *a: Any, **kw: Any) -> Any:
        await unit_run_of(self, *a, **kw)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(StepEngine, "_unit_run", stop_after_the_unit_run)
        runner.invoke(app, ["run", *args])
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    assert EventJournal(tmp_path / "runs" / unit_run).reconstruct().status == "completed"
    assert "unit_run_ended" not in _events_of(tmp_path, wave)
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"] = [t for t in tasks["tasks"] if t["id"] != "T-2"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")

    result = runner.invoke(app, ["resume", *args])

    end = _ends(tmp_path, wave)["P"]
    assert (end["run_id"], end["landed_tasks"]) == (unit_run, ["T-1", "T-2", "T-3"]), result.output
    assert end["met_criteria"]["T-1"]["ac"] == [1], result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-3": "done"}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_kept_task_passed_again_after_another_run_completed_it_is_still_the_units_to_land(tmp_path: Path) -> None:
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"if test {{{{task.id}}}} = T-0; then test -e {tmp_path}/zero || exit 75; "
        f"else test -e {tmp_path}/one && exit 0; test -e {tmp_path}/park && exit 75; exit 1; fi",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, doc, "T-0", "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    wave_doc = base.read_text(encoding="utf-8")
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the unit run parks on T-0
    _complete_outside(tmp_path, base, args, "T-0")
    (tmp_path / "zero").touch()
    runner.invoke(app, ["resume", *args])  # it passes T-0 after that run, then fails on T-1
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}
    base.write_text(wave_doc, encoding="utf-8")
    _set_status(tmp_path, "T-0", "in_review")
    _set_status(tmp_path, "T-1", "ready")
    (tmp_path / "park").touch()
    runner.invoke(app, ["run", *args])  # the next unit run of P parks on T-1
    wave = _run_of(tmp_path, "wave")[-1]
    unit_run = _run_of(tmp_path, "P")[-1]
    _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-0", "in_review")
    (tmp_path / "one").touch()

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    result = runner.invoke(app, ["resume", *args])

    assert hold is None
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert "T-0" in _ends(tmp_path, wave)["P"]["landed_tasks"], result.output
    assert kept_lane_tasks(tmp_path / "runs") == {}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_unit_run_that_passed_a_task_again_after_another_run_completed_it_still_lands_it(tmp_path: Path) -> None:
    single = _single_doc(tmp_path)
    single["tasks"] = {"provider": "yaml", "transitions": {"success": {"to": "in_review"}}}
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test -e {tmp_path}/ok-{{{{task.id}}}} || exit 75",
        "park_on_exit": 75,
    }
    base, _child, args = _layout(tmp_path, single, "T-0", "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    runner.invoke(app, ["run", *args, "--only", "T-0"])  # parks
    _write(base, doc)
    _set_ready(tmp_path)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # the unit run of P parks on T-0
    (wave,) = _run_of(tmp_path, "wave")
    unit_run = _unit_run(tmp_path, "P")
    _write(base, single)
    (tmp_path / "inside").touch()
    _set_status(tmp_path, "T-0", "ready")
    runner.invoke(app, ["run", *args, "--only", "T-0"])  # completes the run that parked first
    _set_ready(tmp_path)
    (tmp_path / "ok-T-0").touch()
    runner.invoke(app, ["resume", *args])  # the unit run passes T-0 again and parks on T-1
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}
    _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-0", "in_review")
    (tmp_path / "ok-T-1").touch()

    hold = run_hold(tmp_path / "runs", EventJournal(tmp_path / "runs" / unit_run), resume=True)
    result = runner.invoke(app, ["resume", *args])

    assert hold is None
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _ends(tmp_path, wave)["P"]["landed_tasks"] == ["T-0", "T-1"], result.output
    assert kept_lane_tasks(tmp_path / "runs") == {}, result.output


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_removed_lane_leaves_an_overtaken_unit_run_nothing_that_stops_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = tmp_path / "root" / "inside.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("prompt v1\n", encoding="utf-8")
    doc = _doc(tmp_path)
    doc["units"] = {"by": "parent"}
    doc["resume"] = {"on_change": "stop"}
    doc["tasks"]["transitions"]["success"] = {"to": "in_review"}
    doc["modules"]["inside"] = {
        "type": "exec",
        "cmd": f"test {{{{task.id}}}} = T-0 || test -e {tmp_path}/inside && exit 0; "
        f"test -e {tmp_path}/park && exit 75; exit 1",
        "park_on_exit": 75,
        "prompt": str(prompt),
    }
    base, _child, args = _layout(tmp_path, doc, "T-0", "T-1")
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    for task in tasks["tasks"]:
        task["parent_id"] = "P"
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")
    lanes = VanishingLanes(tmp_path / "lanes")
    monkeypatch.setattr("dopflow.cli._workspace_provider", lambda repo, policy: lanes)
    (tmp_path / "before").touch()
    runner.invoke(app, ["run", *args])  # T-0 passes on the lane of P, T-1 fails
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-0"]}
    _set_status(tmp_path, "T-1", "ready")
    (tmp_path / "park").touch()
    parked = runner.invoke(app, ["run", *args])  # the unit run parks on T-1
    statuses = [EventJournal(tmp_path / "runs" / r).reconstruct().status for r in _run_of(tmp_path, "P")]
    assert statuses.count("interrupted") == 1, parked.output
    _complete_outside(tmp_path, base, args, "T-1")
    _set_status(tmp_path, "T-0", "in_review")
    lanes.gone = lambda: True
    _write(base, doc)
    prompt.write_text("prompt v2\n", encoding="utf-8")

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    wave = _run_of(tmp_path, "wave")[-1]
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert _ends(tmp_path, wave)["P"]["status"] == "not_started"
    (gone,) = [e for e in EventJournal(tmp_path / "runs" / wave).read_events() if isinstance(e, KeptLaneGoneEvent)]
    assert gone.tasks == ["T-0"]


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_no_land_wave_interrupted_after_land_skipped_then_landed_clears_kept_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _closable(tmp_path, "true", "T-1")
    append = EventJournal.append

    def stop_after_land_skipped(self: EventJournal, event: Any) -> None:
        append(self, event)
        if getattr(event, "event", None) == "land_skipped":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(EventJournal, "append", stop_after_land_skipped)
        runner.invoke(app, ["run", *args, "--no-land"])
    (tmp_path / "runs" / "scheduler.json").unlink(missing_ok=True)
    (wave,) = _run_of(tmp_path, "wave")
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "interrupted"

    result = runner.invoke(app, ["resume", *args])

    assert result.exit_code == 0, result.output
    assert EventJournal(tmp_path / "runs" / wave).reconstruct().status == "completed", result.output
    assert kept_lane_tasks(tmp_path / "runs") == {}
    assert _statuses_on_board(tmp_path) == {"T-1": "done"}


@pytest.mark.order_free
@pytest.mark.usefixtures("pool_order")
def test_a_completed_unit_run_with_a_kept_mate_lands_the_mate_when_another_task_left_the_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _closable(
        tmp_path,
        f"test {{{{task.id}}}} != T-2 || test -e {tmp_path}/pass-t2",
        "T-1",
        "T-2",
        "T-3",
    )
    _set_status(tmp_path, "T-3", "todo")
    runner.invoke(app, ["run", *args, "--no-land"])  # T-1 passes and lands on kept lane, T-2 fails
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}
    (tmp_path / "pass-t2").touch()
    _set_status(tmp_path, "T-2", "ready")
    _set_status(tmp_path, "T-3", "ready")
    unit_run_of = StepEngine._unit_run

    async def stop_after_the_unit_run(self: StepEngine, *a: Any, **kw: Any) -> Any:
        await unit_run_of(self, *a, **kw)
        raise KeyboardInterrupt

    before = set(_run_of(tmp_path, "wave"))
    with monkeypatch.context() as patch:
        patch.setattr(StepEngine, "_unit_run", stop_after_the_unit_run)
        runner.invoke(app, ["run", *args])
    (wave,) = set(_run_of(tmp_path, "wave")) - before
    board = tmp_path / "repo" / "tasks.yaml"
    tasks = yaml.safe_load(board.read_text(encoding="utf-8"))
    tasks["tasks"] = [t for t in tasks["tasks"] if t["id"] != "T-3"]
    board.write_text(yaml.safe_dump(tasks), encoding="utf-8")

    result = runner.invoke(app, ["resume", *args])

    end = _ends(tmp_path, wave)["P"]
    assert "T-1" in end["landed_tasks"], result.output
    assert end["met_criteria"]["T-1"]["ac"] == [1], result.output
    assert _statuses_on_board(tmp_path) == {"T-1": "done", "T-2": "done"}, result.output


def test_run_hold_reads_each_journal_at_most_once_with_400_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from dopflow.journal import (
        PassEndedEvent,
        PoolStartedEvent,
        RunClosedEvent,
        RunCompletedEvent,
        RunStartedEvent,
        SourceFile,
    )

    runs_dir = tmp_path / "runs"
    wf_path = str(tmp_path / "child.yaml")
    wf_ref = SourceFile(
        path=wf_path, copy_path="workflow.yaml", sha256="a" * 64, extends=[str(tmp_path / "base.yaml")]
    )
    t0 = datetime(2026, 12, 30, 0, 0, tzinfo=UTC)

    def make_run(idx: int) -> tuple[EventJournal, str]:
        ts = (t0 + timedelta(seconds=idx)).isoformat()
        run_id = f"{(t0 + timedelta(seconds=idx)):%Y%m%d-%H%M}-{idx:04x}"
        return EventJournal(runs_dir / run_id), ts

    # Target interrupted single-task run
    target, ts = make_run(0)
    target.append(
        RunStartedEvent(ts=ts, run_id=target.run_id, workflow="child", entry="build", only_task="T-0", workflow_file=wf_ref)
    )

    # 350 ordinary completed single-task runs
    for i in range(1, 351):
        j, ts = make_run(i)
        j.append(RunStartedEvent(ts=ts, run_id=j.run_id, workflow="child", entry="build", only_task=f"S-{i}", workflow_file=wf_ref))
        j.append(RunCompletedEvent(ts=ts, run_id=j.run_id, ok=True, duration_ms=10, landed_tasks=[f"S-{i}"]))

    # 20 completed waves, each with a closed unit run that landed a pass
    idx = 351
    for w in range(20):
        wj, wts = make_run(idx)
        idx += 1
        wj.append(RunStartedEvent(ts=wts, run_id=wj.run_id, workflow="child", entry="build", wave_units=[f"U-{w}"], workflow_file=wf_ref))
        wj.append(PoolStartedEvent(ts=wts, node_id="build/lanes", units=[f"U-{w}"], unit_tasks={f"U-{w}": [f"UT-{w}"]}))
        uj, uts = make_run(idx)
        idx += 1
        uj.append(RunStartedEvent(ts=uts, run_id=uj.run_id, workflow="child", entry="build", only_task=f"U-{w}", wave_run=wj.run_id, unit_tasks=[f"UT-{w}"], workflow_file=wf_ref))
        uj.append(PassEndedEvent(ts=uts, task_id=f"UT-{w}", landed=True))
        uj.append(RunClosedEvent(ts=uts, run_id=uj.run_id, reason="closed"))
        wj.append(RunCompletedEvent(ts=uts, run_id=wj.run_id, ok=True, duration_ms=10))

    # 1 unfinished wave with 10 unit runs (mix of completed, interrupted, closed)
    open_wave, ots = make_run(idx)
    idx += 1
    open_units = [f"OU-{k}" for k in range(10)]
    open_wave.append(RunStartedEvent(ts=ots, run_id=open_wave.run_id, workflow="child", entry="build", wave_units=open_units, workflow_file=wf_ref))
    open_wave.append(PoolStartedEvent(ts=ots, node_id="build/lanes", units=open_units, unit_tasks={u: [f"{u}-1"] for u in open_units}))
    for k, u in enumerate(open_units):
        uj, uts = make_run(idx)
        idx += 1
        uj.append(RunStartedEvent(ts=uts, run_id=uj.run_id, workflow="child", entry="build", only_task=u, wave_run=open_wave.run_id, unit_tasks=[f"{u}-1"], workflow_file=wf_ref))
        uj.append(PassEndedEvent(ts=uts, task_id=f"{u}-1", landed=True))
        if k % 3 == 0:
            uj.append(RunClosedEvent(ts=uts, run_id=uj.run_id, reason="closed"))
        elif k % 3 == 1:
            uj.append(RunCompletedEvent(ts=uts, run_id=uj.run_id, ok=True, duration_ms=10, landed_tasks=[f"{u}-1"]))

    total_runs = idx
    assert total_runs > 400

    reads = 0
    orig_read = EventJournal.read_events

    def counted_read(self: EventJournal) -> list[Any]:
        nonlocal reads
        reads += 1
        return orig_read(self)

    monkeypatch.setattr(EventJournal, "read_events", counted_read)

    assert run_hold(runs_dir, target, resume=True) is None
    assert reads <= total_runs

    reads = 0
    kept_lane_tasks(runs_dir)
    assert reads <= total_runs
