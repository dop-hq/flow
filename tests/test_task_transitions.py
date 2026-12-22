import asyncio
import json
import re
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.protocols import CanonicalStatus, CreatedTask, Task, TaskSpec
from dopflow.schema import TaskTransition, WorkflowSpec, load_workflow
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]


class FakeTasks:
    """A task provider that records every board write."""

    name = "fake"
    capabilities: ClassVar[set[str]] = {"can_comment", "can_check_criteria"}

    def __init__(self, status: CanonicalStatus = "ready") -> None:
        self.task = Task(id="TASK-1", title="Do it", status=status, criteria=["works"])
        self.writes: list[tuple[Any, ...]] = []

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        return [self.task]

    def get_task(self, task_id: str) -> Task:
        return self.task

    def claim(self, task_id: str, owner: str) -> bool:
        raise AssertionError("the engine writes through set_status, not claim")

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        self.writes.append(("status", status, owner))
        self.task.status = status

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        self.writes.append(("labels", add, remove))

    def add_comment(self, task_id: str, body: str) -> None:
        self.writes.append(("comment", body))

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        raise NotImplementedError

    def sync(self) -> None:
        pass

    def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
        self.writes.append(("criteria", ac, dod))


def _wf(
    transitions: dict[str, Any] | None = None, *, edge: dict[str, Any] | None = None, land: bool = False
) -> WorkflowSpec:
    review_step: dict[str, Any] = {"use": "review"}
    if edge is not None:
        review_step["on_findings"] = {"goto": "impl", **edge}
    tasks: dict[str, Any] = {"provider": "yaml"}
    if transitions is not None:
        tasks["transitions"] = transitions
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "tasks": tasks,
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "gate": {"type": "exec", "cmd": "gate"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings", "review.criteria"]},
                "merge": {"type": "exec", "cmd": "merge"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "gate", "on_fail": {"goto": "impl", "max": 1}},
                    review_step,
                ],
                "land": [{"use": "merge"}],
            },
            **({"scheduler": {"land": "land"}} if land else {}),
        }
    )


def _run(
    tmp_path: Path,
    wf: WorkflowSpec,
    tasks: FakeTasks,
    *,
    gate_fails: bool = False,
    impl_fails: bool = False,
    findings: list[Any] | None = None,
    merge_fails: bool = False,
    no_land: bool = False,
) -> Any:
    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "merge":
            tasks.writes.append(("merge",))
            if merge_fails:
                return ExecResult(1, stderr="not a fast-forward")
        if cmd == "impl" and impl_fails:
            return ExecResult(1, stderr="impl broke")
        if cmd == "gate" and gate_fails:
            return ExecResult(1, stderr="tests red")
        if cmd == "rev":
            out = {"findings": findings or [], "criteria": [{"kind": "ac", "index": 1, "met": True}]}
            return ExecResult(0, stdout="```json\n" + json.dumps(out) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner,
        land=not no_land,
    )
    return asyncio.run(engine.run(only_task="TASK-1"))


_BLOCKED = {
    "failure": {"to": "blocked", "labels": {"add": ["needs-human"]}, "comment": "run {{run.id}} {{transition.event}}: {{transition.reason}}"},
    "exhausted": {"to": "blocked", "comment": "{{transition.event}} {{task.id}}: {{transition.reason}}\n{{transition.findings}}"},
}


# ------------------------------------------------------------------ schema (AC #1)


def test_defaults_start_in_progress_success_in_review_and_nothing_on_failure() -> None:
    t = _wf().tasks.transitions
    assert t.start == TaskTransition(to="in_progress")
    assert t.success == TaskTransition(to="in_review")
    assert t.landed is None and t.failure is None and t.exhausted is None


def test_transitions_accept_landed() -> None:
    t = _wf({"landed": {"to": "done", "comment": "landed in {{run.id}}"}}).tasks.transitions
    assert t.landed == TaskTransition(to="done", comment="landed in {{run.id}}")


def test_unknown_event_fails_naming_the_valid_ones() -> None:
    with pytest.raises(ValidationError, match="unknown transition event abort; valid events: start, success, landed, failure, exhausted"):
        _wf({"abort": {"to": "blocked"}})


def test_unknown_canonical_status_fails_naming_the_valid_ones() -> None:
    with pytest.raises(ValidationError, match=re.escape("'todo', 'ready', 'in_progress', 'in_review', 'done' or 'blocked'")):
        _wf({"failure": {"to": "stuck"}})


def test_dop_validate_checks_transitions(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: t\ntasks:\n  transitions:\n    failure: {to: blocked, comment: 'x'}\n"
        "modules:\n  gate:\n    type: exec\n    cmd: 'true'\nflows:\n  build:\n    - use: gate\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf_file)])
    assert res.exit_code == 0, res.output
    wf_file.write_text(wf_file.read_text().replace("failure:", "failed:"), encoding="utf-8")
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "300"})
    assert res.exit_code != 0
    assert "valid events: start, success, landed, failure, exhausted" in res.output


# ------------------------------------------------------------------ engine (AC #1, #2, #3)


def test_default_run_claims_then_sets_in_review_after_checking_criteria(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(), tasks)
    assert outcome.ok, outcome.error
    assert tasks.writes == [
        ("status", "in_progress", "lane-TASK-1"),
        ("criteria", [1], []),
        ("status", "in_review", None),
    ]


def test_default_failure_writes_nothing_after_the_claim(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(), tasks, impl_fails=True)
    assert not outcome.ok
    assert tasks.writes == [("status", "in_progress", "lane-TASK-1")]


def test_failed_run_applies_the_failure_transition(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_BLOCKED), tasks, impl_fails=True)
    assert not outcome.ok
    assert tasks.writes[1:] == [
        ("status", "blocked", None),
        ("labels", ["needs-human"], []),
        ("comment", f"run {outcome.run_id} failure: impl broke"),
    ]


def test_exhausted_on_fail_loop_applies_the_exhausted_transition(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_BLOCKED), tasks, gate_fails=True)
    assert not outcome.ok
    assert "on_fail max=1 exhausted" in (outcome.error or "")
    assert tasks.writes[1] == ("status", "blocked", None)
    kind, body = tasks.writes[2]
    assert kind == "comment"
    assert body.startswith("exhausted TASK-1: ") and "tests red" in body
    assert len(tasks.writes) == 3


def test_exhausted_on_findings_loop_comment_carries_the_open_findings(tmp_path: Path) -> None:
    tasks = FakeTasks()
    finding = {"severity": "high", "file": "src/x.py", "line": 3, "body": "off by one"}
    outcome = _run(tmp_path, _wf(_BLOCKED, edge={"max": 1}), tasks, findings=[finding])
    assert not outcome.ok
    assert tasks.writes[1] == ("status", "blocked", None)
    assert tasks.writes[2][0] == "comment"
    assert "on_findings max=1 exhausted" in tasks.writes[2][1]
    assert tasks.writes[2][1].endswith("- [high] src/x.py:3 off by one")


def test_exhausted_pass_loop_applies_success(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_BLOCKED, edge={"max": 1, "exhausted": "pass"}), tasks, findings=[{"body": "x"}])
    assert outcome.ok, outcome.error
    assert tasks.writes[-1] == ("status", "in_review", None)


def test_null_start_and_success_write_nothing(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf({"start": None, "success": None}), tasks)
    assert outcome.ok, outcome.error
    assert tasks.writes == []


def test_failing_board_write_keeps_the_run_failure(tmp_path: Path) -> None:
    class Refusing(FakeTasks):
        def set_status(self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None) -> None:
            if status == "blocked":
                raise RuntimeError("no blocked status")
            super().set_status(task_id, status, note, owner)

    outcome = _run(tmp_path, _wf(_BLOCKED), Refusing(), impl_fails=True)
    assert not outcome.ok
    assert outcome.error == "impl broke; board transition failure failed: no blocked status"


def test_resumed_run_of_a_blocked_task_applies_no_start(tmp_path: Path) -> None:
    tasks = FakeTasks()
    crash = True

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if crash and cmd == "gate":
            raise KeyboardInterrupt
        if cmd == "rev":
            return ExecResult(0, stdout='```json\n{"findings": [], "criteria": []}\n```')
        return ExecResult(0)

    engine = StepEngine(
        _wf(_BLOCKED), runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(engine.run(only_task="TASK-1"))
    tasks.task.status = "blocked"
    tasks.writes.clear()
    crash = False
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.resumed and outcome.ok, outcome.error
    assert tasks.writes == [("status", "in_review", None)]


# ------------------------------------------------------------------ landed


_LANDED = {"landed": {"to": "done"}, **_BLOCKED}


def test_landed_run_applies_landed_after_checking_criteria(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_LANDED, land=True), tasks)
    assert outcome.ok, outcome.error
    assert tasks.writes == [
        ("status", "in_progress", "lane-TASK-1"),
        ("merge",),
        ("criteria", [1], []),
        ("status", "done", None),
    ]


def test_ok_run_with_no_land_applies_success_not_landed(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_LANDED, land=True), tasks, no_land=True)
    assert outcome.ok, outcome.error
    assert ("merge",) not in tasks.writes
    assert tasks.writes[-2:] == [("criteria", [1], []), ("status", "in_review", None)]


def test_ok_run_without_a_land_flow_applies_success(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_LANDED), tasks)
    assert outcome.ok, outcome.error
    assert tasks.writes[-1] == ("status", "in_review", None)


def test_landed_run_applies_success_when_landed_is_not_configured(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_BLOCKED, land=True), tasks)
    assert outcome.ok, outcome.error
    assert ("merge",) in tasks.writes
    assert tasks.writes[-2:] == [("criteria", [1], []), ("status", "in_review", None)]


def test_landed_set_to_null_writes_nothing(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf({"landed": None}, land=True), tasks)
    assert outcome.ok, outcome.error
    assert tasks.writes == [("status", "in_progress", "lane-TASK-1"), ("merge",)]


def test_failed_landing_applies_failure(tmp_path: Path) -> None:
    tasks = FakeTasks()
    outcome = _run(tmp_path, _wf(_LANDED, land=True), tasks, merge_fails=True)
    assert not outcome.ok
    assert tasks.writes[1:] == [
        ("merge",),
        ("status", "blocked", None),
        ("labels", ["needs-human"], []),
        ("comment", f"run {outcome.run_id} failure: not a fast-forward"),
    ]


def test_engine_hard_codes_no_status_name() -> None:
    engine = sorted((REPO / "src" / "dopflow" / "engine").glob("*.py"))
    source = "\n".join(path.read_text(encoding="utf-8") for path in engine)
    for status in ("todo", "ready", "in_progress", "in_review", "done", "blocked"):
        assert f'"{status}"' not in source and f"'{status}'" not in source, status
    assert ".claim(" not in source


# ------------------------------------------------------------------ dopflow.yaml (AC #4)


def test_dopflow_yaml_blocks_failed_and_exhausted_runs_with_a_comment() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    assert wf.tasks.blocked_label == "blocked"
    t = wf.tasks.transitions
    assert t.failure is not None and t.exhausted is not None
    assert t.failure.to == t.exhausted.to == "blocked"
    for tr in (t.failure, t.exhausted):
        assert tr.comment and "{{run.id}}" in tr.comment and "{{transition.reason}}" in tr.comment
    assert "{{transition.findings}}" in t.exhausted.comment
    assert t.success == TaskTransition(to="in_review")
    assert t.landed == TaskTransition(to="done")
    res = CliRunner().invoke(app, ["validate", str(REPO / "dopflow.yaml")])
    assert res.exit_code == 0, res.output


# ------------------------------------------------------------------ journal of board transitions


def _board_events(tmp_path: Path, outcome: Any) -> list[Any]:
    from dopflow.journal import BoardTransitionEvent, EventJournal

    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    return [e for e in events if isinstance(e, BoardTransitionEvent)]


def _summary(events: list[Any]) -> list[tuple[Any, ...]]:
    return [(e.task_id, e.task_event, e.status, e.labels_added, e.labels_removed, e.ok, e.error) for e in events]


def test_start_and_success_transitions_are_journaled(tmp_path: Path) -> None:
    outcome = _run(tmp_path, _wf(), FakeTasks())
    assert outcome.ok, outcome.error
    assert _summary(_board_events(tmp_path, outcome)) == [
        ("TASK-1", "start", "in_progress", [], [], True, None),
        ("TASK-1", "success", "in_review", [], [], True, None),
    ]


def test_landed_transition_is_journaled(tmp_path: Path) -> None:
    wf = _wf({"landed": {"to": "done", "labels": {"remove": ["wip"]}}}, land=True)
    outcome = _run(tmp_path, wf, FakeTasks())
    assert outcome.ok, outcome.error
    assert _summary(_board_events(tmp_path, outcome))[-1] == ("TASK-1", "landed", "done", [], ["wip"], True, None)


def test_failure_and_exhausted_transitions_are_journaled_with_labels(tmp_path: Path) -> None:
    failed = _run(tmp_path, _wf(_BLOCKED), FakeTasks(), impl_fails=True)
    assert _summary(_board_events(tmp_path, failed))[-1] == (
        "TASK-1", "failure", "blocked", ["needs-human"], [], True, None
    )
    exhausted = _run(tmp_path, _wf(_BLOCKED), FakeTasks(), gate_fails=True)
    assert _summary(_board_events(tmp_path, exhausted))[-1] == ("TASK-1", "exhausted", "blocked", [], [], True, None)


def test_failing_board_write_is_journaled_with_the_error(tmp_path: Path) -> None:
    class Refusing(FakeTasks):
        def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
            raise RuntimeError("label store down")

    outcome = _run(tmp_path, _wf(_BLOCKED), Refusing(), impl_fails=True)
    assert outcome.error == "impl broke; board transition failure failed: label store down"
    assert _summary(_board_events(tmp_path, outcome))[-1] == (
        "TASK-1", "failure", "blocked", ["needs-human"], [], False, "label store down"
    )


def test_failing_start_transition_leaves_well_formed_journal(tmp_path: Path) -> None:
    from dopflow.journal import (
        BoardTransitionEvent,
        EventJournal,
        RunCompletedEvent,
        RunStartedEvent,
    )

    class RefusingStart(FakeTasks):
        def set_status(self, task_id: str, status: str, *, note: str | None = None, owner: str | None = None) -> None:
            raise RuntimeError("board unavailable")

    with pytest.raises(RuntimeError, match="board unavailable"):
        _run(tmp_path, _wf(), RefusingStart())

    run_dirs = [d for d in (tmp_path / "runs").iterdir() if d.is_dir()]
    assert len(run_dirs) == 1
    events = EventJournal(run_dirs[0]).read_events()
    assert any(isinstance(e, RunStartedEvent) for e in events)
    assert any(isinstance(e, BoardTransitionEvent) and e.task_event == "start" and not e.ok for e in events)
    assert isinstance(events[-1], RunCompletedEvent)
    assert events[-1].ok is False
    assert "board unavailable" in (events[-1].error or "")


def test_null_transition_journals_nothing(tmp_path: Path) -> None:
    outcome = _run(tmp_path, _wf({"start": None, "success": None}), FakeTasks())
    assert outcome.ok, outcome.error
    assert _board_events(tmp_path, outcome) == []


def test_board_transition_formats_on_one_line() -> None:
    from dopflow.journal import BoardTransitionEvent, format_event

    ok = BoardTransitionEvent(task_id="T-1", task_event="failure", status="blocked", labels_added=["needs-human"])
    assert format_event(ok).endswith("board_transition T-1 failure -> blocked · labels +needs-human · written")
    bad = BoardTransitionEvent(task_id="T-1", task_event="start", status="in_progress", ok=False, error="a\nb")
    assert "\n" not in format_event(bad)
    assert format_event(bad).endswith("T-1 start -> in_progress · write failed: a b")
