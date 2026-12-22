"""A node that delivers `task.park` ({reason, kind}) ends its task's run with the task event
`parked`: no failure, the task goes to a person through `tasks.transitions.parked`."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_report import runner as report_runner
from test_scheduler import Sessions, _engine, _tasks
from test_task_transitions import FakeTasks
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    LaneReleaseEvent,
    RunCompletedEvent,
    format_event,
)
from dopflow.outputs import OutputError, deliver, write_declared
from dopflow.protocols import SessionRequest
from dopflow.report import build_report, build_reports, render_report, render_reports
from dopflow.scheduler import Scheduler, render_status
from dopflow.schema import TaskTransition, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

PARK = {"reason": "Which API version should the client target?", "kind": "question"}

_PARKED = {
    "parked": {
        "to": "todo",
        "labels": {"add": ["parked"]},
        "comment": "Ask: {{transition.reason}} ({{transition.kind}}, run {{run.id}})",
    },
    "failure": {"to": "blocked"},
}


def _wf(transitions: dict[str, Any] | None = None, *, impl_outputs: list[Any] | None = None) -> WorkflowSpec:
    tasks: dict[str, Any] = {"provider": "yaml"}
    if transitions is not None:
        tasks["transitions"] = transitions
    return WorkflowSpec.model_validate(
        {
            "name": "park",
            "tasks": tasks,
            "modules": {
                "impl": {"type": "exec", "cmd": "impl", "outputs": impl_outputs or ["task.park"]},
                "gate": {"type": "exec", "cmd": "gate"},
            },
            "flows": {"build": [{"use": "impl"}, {"use": "gate"}]},
        }
    )


def _run(
    tmp_path: Path, wf: WorkflowSpec, tasks: FakeTasks, *, stdout: str = "", impl_code: int = 0
) -> tuple[Any, list[str]]:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "impl":
            return ExecResult(impl_code, stdout=stdout, stderr="impl broke" if impl_code else "")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    return asyncio.run(engine.run(only_task="TASK-1")), calls


def _parks(park: dict[str, Any] | None = None) -> str:
    return "```json\n" + json.dumps({"task.park": park or PARK}) + "\n```"


def _events(tmp_path: Path, run_id: str) -> list[Any]:
    return EventJournal(tmp_path / "runs" / run_id).read_events()


# ------------------------------------------------------------------ AC #1: the output ends the run parked


def test_a_delivered_park_ends_the_run_with_the_event_parked(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout=_parks())
    assert calls == ["impl"]  # the gate never runs
    assert not outcome.ok and outcome.task_park is not None
    assert outcome.task_park.model_dump() == PARK
    assert outcome.parked is False  # not a quota park: the run is over, not interrupted
    assert outcome.state.status == "parked"
    assert outcome.state.park is not None and outcome.state.park.reason == PARK["reason"]
    completed = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, RunCompletedEvent)]
    assert len(completed) == 1 and completed[0].park is not None and completed[0].park.kind == "question"
    assert "parked (question): Which API version" in format_event(completed[0])


def test_a_run_without_a_park_goes_on(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout="done")
    assert outcome.ok, outcome.error
    assert calls == ["impl", "gate"] and outcome.task_park is None
    assert outcome.state.status == "completed"


def _edge_run(
    tmp_path: Path, on_fail: dict[str, Any], parker: str, *, fix_first: bool = False
) -> tuple[Any, list[str]]:
    """`gate` fails once; its `on_fail` edge runs `fix` (a module, or inside the flow `repair`) and
    `merge`; the module named `parker` delivers a park and leaves its required output out."""
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == parker:
            return ExecResult(0, stdout=_parks())
        if cmd == "gate" and calls.count("gate") == 1:
            return ExecResult(1, stderr="tests red")
        return ExecResult(0, stdout='```json\n{"fix.done": true}\n```')

    wf = WorkflowSpec.model_validate(
        {
            "name": "park-edge",
            "tasks": {"provider": "yaml", "transitions": _PARKED},
            "modules": {
                "gate": {"type": "exec", "cmd": "gate"},
                "fix": {"type": "exec", "cmd": "fix", "outputs": ["fix.done", "task.park"]},
                "merge": {"type": "exec", "cmd": "merge", "outputs": ["fix.done", "task.park"]},
                "after": {"type": "exec", "cmd": "after"},
            },
            "flows": {
                "build": [
                    *([{"use": "fix"}] if fix_first else []),
                    {"use": "gate", "on_fail": on_fail},
                    {"use": "after"},
                ],
                "repair": [{"use": "fix"}],
            },
        }
    )
    tasks = FakeTasks()
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert tasks.writes[-3:-1] == [("status", "todo", None), ("labels", ["parked"], [])], tasks.writes
    return outcome, calls


@pytest.mark.parametrize(
    ("on_fail", "parker", "expected_calls"),
    [
        ({"call": "fix", "max": 2}, "fix", ["gate", "fix"]),  # the called module parks
        ({"call": "fix", "then": "merge", "max": 2}, "merge", ["gate", "fix", "merge"]),  # its `then` module parks
        ({"call": "repair", "max": 2}, "fix", ["gate", "fix"]),  # a step of the called flow parks
    ],
)
def test_a_module_run_through_an_edge_parks_the_run(
    tmp_path: Path, on_fail: dict[str, Any], parker: str, expected_calls: list[str]
) -> None:
    outcome, calls = _edge_run(tmp_path, on_fail, parker)
    assert outcome.task_park is not None and outcome.task_park.model_dump() == PARK, outcome.error
    assert outcome.state.status == "parked"
    assert calls == expected_calls  # neither the gate nor the next step runs again


def test_the_then_module_of_a_goto_edge_parks_the_run(tmp_path: Path) -> None:
    outcome, calls = _edge_run(tmp_path, {"goto": "fix", "then": "merge", "max": 2}, "merge", fix_first=True)
    assert outcome.task_park is not None and outcome.state.status == "parked", outcome.error
    assert calls == ["fix", "gate", "fix", "merge"]


def test_task_park_is_always_optional() -> None:
    mod = _wf().modules["impl"]
    assert mod.outputs == ["task.park"] and mod.optional_outputs == ["task.park"]


def test_a_park_stands_in_for_the_other_required_outputs(tmp_path: Path) -> None:
    wf = _wf(_PARKED, impl_outputs=["review.findings", "task.park"])
    outcome, _ = _run(tmp_path, wf, FakeTasks(), stdout=_parks())
    assert outcome.task_park is not None, outcome.error
    # without a park the required output is still required
    outcome, _ = _run(tmp_path / "b", wf, FakeTasks(), stdout="{}")
    assert not outcome.ok and outcome.task_park is None
    assert "declared output missing: review.findings" in (outcome.error or "")


def test_a_park_of_a_failing_node_still_parks(tmp_path: Path) -> None:
    outcome, _ = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout=_parks(), impl_code=1)
    assert outcome.task_park is not None and outcome.state.status == "parked"


@pytest.mark.parametrize("value", [{"reason": "x"}, {"kind": "question"}, {"reason": "", "kind": "q"}, "why?"])
def test_an_invalid_park_fails_the_node(tmp_path: Path, value: Any) -> None:
    outcome, _ = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout="```json\n" + json.dumps({"task.park": value}) + "\n```")
    assert not outcome.ok and outcome.task_park is None
    assert "invalid output task.park" in (outcome.error or "")


def test_dop_output_checks_a_park(tmp_path: Path) -> None:
    write_declared(tmp_path, ["task.park"], optional=["task.park"])
    declared = json.loads((tmp_path / "declared.json").read_text())["outputs"]["task.park"]
    assert declared["optional"] is True and set(declared["schema"]["required"]) == {"reason", "kind"}
    with pytest.raises(OutputError, match="invalid output task.park"):
        deliver(tmp_path, "task.park", json.dumps({"reason": "x"}))
    deliver(tmp_path, "task.park", json.dumps(PARK))
    assert json.loads((tmp_path / "task.park.json").read_text()) == PARK


def test_an_agent_parks_through_its_output_file(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    sessions = Sessions()

    async def park(req: SessionRequest) -> None:
        deliver(Path(req.env["DOP_OUTPUT_DIR"]), "task.park", json.dumps(PARK))

    sessions.hooks["T-1"] = park
    wf = WorkflowSpec.model_validate(
        {
            "name": "park-agent",
            "tasks": {"provider": "yaml", "transitions": _PARKED},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}",
                         "outputs": [{"name": "task.park", "optional": True}]},
                "commit": {"type": "exec", "cmd": "echo commit"},
            },
            "flows": {"build": [{"use": "impl"}, {"use": "commit"}]},
        }
    )
    outcome = asyncio.run(_engine(wf, tmp_path, tasks, sessions).run(only_task="T-1"))
    assert outcome.task_park is not None and outcome.task_park.kind == "question"
    task = tasks.get_task("T-1")
    assert task.status == "todo" and "parked" in task.labels


def test_a_parked_run_keeps_its_lane_and_is_not_resumed(tmp_path: Path) -> None:
    from dopflow.journal import find_open_runs, find_resumable_run

    outcome, _ = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout=_parks())
    releases = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, LaneReleaseEvent)]
    assert [(e.released, e.reason) for e in releases] == [(False, "the task parked")]
    assert find_resumable_run(tmp_path / "runs", workflow="park", only_task="TASK-1") is None
    assert find_open_runs(tmp_path / "runs") == []


# ------------------------------------------------------------------ AC #2: tasks.transitions.parked


def test_transitions_accept_parked_and_default_to_nothing() -> None:
    assert _wf().tasks.transitions.parked is None
    t = _wf(_PARKED).tasks.transitions
    assert t.parked == TaskTransition.model_validate(_PARKED["parked"])
    with pytest.raises(ValidationError, match="valid events: start, success, landed, failure, exhausted, parked"):
        _wf({"park": {"to": "todo"}})


def test_parked_transition_writes_status_labels_and_the_comment_with_the_reason(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome, _ = _run(tmp_path, _wf(_PARKED), tasks, stdout=_parks())
    assert tasks.writes == [
        ("status", "in_progress", "lane-TASK-1"),
        ("status", "todo", None),
        ("labels", ["parked"], []),
        ("comment", f"Ask: {PARK['reason']} (question, run {outcome.run_id})"),
    ]
    board = [e for e in _events(tmp_path, outcome.run_id) if isinstance(e, BoardTransitionEvent)]
    assert (board[-1].task_event, board[-1].status, board[-1].labels_added, board[-1].ok) == (
        "parked", "todo", ["parked"], True
    )


def test_without_a_parked_transition_a_park_writes_nothing_after_the_claim(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome, _ = _run(tmp_path, _wf({"failure": {"to": "blocked"}}), tasks, stdout=_parks())
    assert outcome.task_park is not None
    assert tasks.writes == [("status", "in_progress", "lane-TASK-1")]  # no failure transition either


def test_a_failing_parked_write_is_reported_with_the_park(tmp_path: Path) -> None:
    class Refusing(FakeTasks):
        def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
            raise RuntimeError("label store down")

    outcome, _ = _run(tmp_path, _wf(_PARKED), Refusing(), stdout=_parks())
    assert outcome.task_park is not None
    assert outcome.error == "board transition parked failed: label store down"


# ------------------------------------------------------------------ AC #3: dop report, dop status, dop run


def test_report_shows_a_parked_task_apart_from_failed_ones(tmp_path: Path) -> None:
    parked, _ = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout=_parks())
    failed, _ = _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout="", impl_code=1)
    runs = tmp_path / "runs"
    report = build_report(EventJournal(runs / parked.run_id))
    assert report["outcome"] == "parked" and report["error"] is None
    assert report["tasks"][0]["outcome"] == "parked"
    assert report["tasks"][0]["park"] == PARK
    text = render_report(report)
    assert "· parked ·" in text.splitlines()[0]
    assert f"park: question · {PARK['reason']}" in text
    failed_report = build_report(EventJournal(runs / failed.run_id))
    assert failed_report["outcome"] == "failed" and failed_report["tasks"][0]["park"] is None

    both = build_reports([EventJournal(runs / parked.run_id), EventJournal(runs / failed.run_id)])
    assert both["total"]["parked"] == 1 and both["total"]["failed"] == 1
    assert "1 failed · 1 parked" in render_reports(both)
    res = report_runner.invoke(app, ["report", parked.run_id, "--runs-dir", str(runs)])
    assert res.exit_code == 0 and "park: question" in res.output


def test_status_shows_the_latest_parked_run_as_parked(tmp_path: Path) -> None:
    _run(tmp_path, _wf(_PARKED), FakeTasks(), stdout=_parks())
    res = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")], env={"COLUMNS": "300"})
    assert res.exit_code == 0, res.output
    assert "status=parked" in res.output and f"Parked: question · {PARK['reason']}" in res.output
    assert "Error:" not in res.output


def test_scheduler_counts_parked_units_apart_and_goes_on(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    sessions = Sessions(fail={"T-3"})

    async def park(req: SessionRequest) -> None:
        deliver(Path(req.env["DOP_OUTPUT_DIR"]), "task.park", json.dumps(PARK))

    sessions.hooks["T-1"] = park
    wf = WorkflowSpec.model_validate(
        {
            "name": "park-sched",
            "tasks": {"provider": "yaml", "transitions": _PARKED},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}",
                         "outputs": ["task.park"]},
                "commit": {"type": "exec", "cmd": "echo commit"},
            },
            "flows": {"build": [{"use": "impl"}, {"use": "commit"}]},
        }
    )
    outcome = asyncio.run(Scheduler(_engine(wf, tmp_path, tasks, sessions), tasks=tasks).run())
    by_unit = {u.unit_id: u for u in outcome.units}
    assert set(by_unit) == {"T-1", "T-2", "T-3"}  # a park does not stop the scheduler
    assert by_unit["T-1"].task_park is not None and not by_unit["T-1"].parked
    assert "parked on quota" not in outcome.stop_reason
    assert not outcome.ok  # T-3 failed
    state = json.loads((tmp_path / "runs" / "scheduler.json").read_text())
    assert {u: info["status"] for u, info in state["units"].items()} == {
        "T-1": "parked", "T-2": "ok", "T-3": "failed"
    }
    from rich.console import Console

    console = Console(width=300, record=True)
    console.print(render_status(tmp_path / "runs", state))
    assert "done 3 (failed 1, parked 1)" in console.export_text()


def test_scheduler_with_only_parked_units_is_ok(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    sessions = Sessions()

    async def park(req: SessionRequest) -> None:
        deliver(Path(req.env["DOP_OUTPUT_DIR"]), "task.park", json.dumps(PARK))

    sessions.hooks["T-1"] = park
    wf = WorkflowSpec.model_validate(
        {
            "name": "park-ok",
            "tasks": {"provider": "yaml", "transitions": _PARKED},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "x", "outputs": ["task.park"]},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    outcome = asyncio.run(Scheduler(_engine(wf, tmp_path, tasks, sessions), tasks=tasks).run())
    assert outcome.ok and outcome.units[0].task_park is not None


def test_cli_run_reports_a_park_and_exits_zero(tmp_path: Path) -> None:
    import yaml
    from test_scheduler import FakeHarness, _policy

    from dopflow.harnesses import register_harness, unregister_harness

    tasks_file = tmp_path / "tasks.yaml"
    _tasks(tasks_file, {"id": "T-1"})
    wf = WorkflowSpec.model_validate(
        {
            "name": "cli-park",
            "tasks": {"provider": "yaml", "transitions": _PARKED},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "x", "outputs": ["task.park"]},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump(wf.model_dump(mode="json")), encoding="utf-8")
    pol_file = tmp_path / "policy.yaml"
    pol_file.write_text(yaml.safe_dump(_policy().model_dump(mode="json")), encoding="utf-8")
    sessions = Sessions()

    async def park(req: SessionRequest) -> None:
        deliver(Path(req.env["DOP_OUTPUT_DIR"]), "task.park", json.dumps(PARK))

    sessions.hooks["T-1"] = park
    register_harness("claude", lambda: FakeHarness("claude", sessions))
    try:
        args = ["--policy", str(pol_file), "--tasks", str(tasks_file), "--repo", str(tmp_path),
                "--runs-dir", str(tmp_path / "runs")]
        res = CliRunner().invoke(app, ["run", str(wf_file), "--only", "T-1", *args], env={"COLUMNS": "300"})
        assert res.exit_code == 0, res.output
        assert "parked" in res.output and PARK["reason"] in res.output
        sched = CliRunner().invoke(app, ["run", str(wf_file), *args], env={"COLUMNS": "300"})
        assert sched.exit_code == 0, sched.output
    finally:
        unregister_harness("claude")
