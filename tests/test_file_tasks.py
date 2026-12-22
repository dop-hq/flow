"""A `file-tasks` step hands a node's task drafts (`TaskSpec`) to the task provider and delivers the
created task IDs in its `into:` output."""

import asyncio
import inspect
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.diagram import to_mermaid
from dopflow.engine import StepEngine, build_plan
from dopflow.engine.nodes import ExecResult
from dopflow.journal import EventJournal, NodeCompletedEvent, TaskCreatedEvent, format_event
from dopflow.outputs import TASK_DRAFTS, OutputError, output_schema, write_declared
from dopflow.protocols import (
    CONTRACT_VERSION,
    CreatedTask,
    SessionRequest,
    SessionResult,
    Task,
    TaskProvider,
    TaskSpec,
)
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow.validation import validate_workflow

REPO = Path(__file__).resolve().parents[1]

DRAFTS = [
    {"title": "Fix the parser", "description": "It drops the last line.", "criteria": ["the last line parses"]},
    {"title": "Test the parser", "status": "ready", "labels": ["fix"], "dependencies": [0, "TASK-1"]},
]


def _data(
    *, labels: list[str] | None = None, triage: dict[str, Any] | None = None, after: str = "use {{fix.created}}"
) -> dict[str, Any]:
    step: dict[str, Any] = {"id": "file-fixes", "type": "file-tasks", "from": "fix.tasks", "into": "fix.created"}
    if labels is not None:
        step["labels"] = labels
    return {
        "name": "t",
        "modules": {
            "triage": triage or {"type": "exec", "cmd": "triage", "outputs": ["fix.tasks"]},
            "after": {"type": "exec", "cmd": after},
        },
        "flows": {"build": [{"use": "triage"}, step, {"use": "after"}]},
    }


# ------------------------------------------------------------------ AC #1: TaskSpec and the contract


def test_task_spec_carries_the_draft_fields() -> None:
    spec = TaskSpec.model_validate(DRAFTS[1])
    assert spec.status == "ready" and spec.labels == ["fix"] and spec.dependencies == [0, "TASK-1"]
    assert TaskSpec(title="t").status == "todo" and TaskSpec(title="t").kind == "task"
    assert set(TaskSpec.model_fields) == {
        "title", "description", "criteria", "status", "labels", "parent_id", "dependencies", "kind", "tier",
    }
    with pytest.raises(ValidationError):
        TaskSpec.model_validate({"title": "t", "status": "done"})
    with pytest.raises(ValidationError):
        TaskSpec.model_validate({"title": " "})
    with pytest.raises(ValidationError):
        TaskSpec.model_validate({"title": "t", "owner": "x"})


def test_create_task_takes_a_task_spec_and_the_contract_major_is_bumped() -> None:
    hints = inspect.get_annotations(TaskProvider.create_task, eval_str=True)
    assert hints == {"spec": TaskSpec, "return": CreatedTask}
    assert int(CONTRACT_VERSION.split(".")[0]) >= 2
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = changelog.split("## [Unreleased]", 1)[1].split("\n## ", 1)[0]
    assert "TaskSpec" in unreleased and "create_task" in unreleased and "2.0" in unreleased


# ------------------------------------------------------------------ AC #3: the drafts schema


def test_the_from_output_gets_the_task_spec_list_schema() -> None:
    wf = WorkflowSpec.model_validate(_data())
    assert wf.modules["triage"].output_shapes == {"fix.tasks": TASK_DRAFTS}
    assert output_schema("fix.tasks", shape=TASK_DRAFTS)["type"] == "array"


def test_declared_json_carries_the_drafts_schema_of_an_agent_node(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_data(triage={"type": "agent", "prompt": "triage", "outputs": ["fix.tasks"]}))
    seen: dict[str, Any] = {}

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            out = Path(req.env["DOP_OUTPUT_DIR"])
            seen.update(json.loads((out / "declared.json").read_text())["outputs"])
            (out / "fix.tasks.json").write_text("[]", encoding="utf-8")
            return SessionResult(ok=True, session_id="s")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), harness_factory=lambda n: Harness(),
        exec_runner=_runner(None), harness_override="claude",
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert seen["fix.tasks"]["shape"] == TASK_DRAFTS
    assert seen["fix.tasks"]["schema"]["type"] == "array"
    assert "TaskSpec" in json.dumps(seen["fix.tasks"]["schema"])


def _dop_output(out_dir: Path, key: str, value: Any) -> Any:
    return CliRunner(env={"DOP_OUTPUT_DIR": str(out_dir)}).invoke(app, ["output", key, json.dumps(value)])


@pytest.mark.parametrize(
    "drafts, message",
    [
        ({"title": "not a list"}, "not a list"),
        ([{"description": "no title"}], "title"),
        ([{"title": "t", "status": "in_progress"}], "status"),
        ([{"title": "a", "dependencies": [0]}], "earlier draft"),
        ([{"title": "a"}, {"title": "b", "dependencies": [5]}], "earlier draft"),
    ],
)
def test_dop_output_refuses_an_invalid_draft_inside_the_session(tmp_path: Path, drafts: Any, message: str) -> None:
    write_declared(tmp_path, ["fix.tasks"], shapes={"fix.tasks": TASK_DRAFTS})
    res = _dop_output(tmp_path, "fix.tasks", drafts)
    assert res.exit_code != 0
    assert message in res.output and "expected schema" in res.output
    assert not (tmp_path / "fix.tasks.json").exists()


def test_dop_output_writes_valid_drafts(tmp_path: Path) -> None:
    write_declared(tmp_path, ["fix.tasks"], shapes={"fix.tasks": TASK_DRAFTS})
    res = _dop_output(tmp_path, "fix.tasks", DRAFTS)
    assert res.exit_code == 0, res.output
    written = json.loads((tmp_path / "fix.tasks.json").read_text())
    assert [d["title"] for d in written] == ["Fix the parser", "Test the parser"]
    assert written[0]["status"] == "todo"


def test_a_from_no_earlier_step_declares_is_refused() -> None:
    data = _data()
    data["flows"]["build"] = [data["flows"]["build"][1], data["flows"]["build"][0], data["flows"]["build"][2]]
    with pytest.raises(ValidationError, match="from: 'fix.tasks' is no output a module of an earlier step declares"):
        WorkflowSpec.model_validate(data)
    data = _data()
    data["flows"]["build"][1]["from"] = "fix.unknown"
    with pytest.raises(ValidationError, match="fix.unknown"):
        WorkflowSpec.model_validate(data)


def test_a_from_produced_in_a_subflow_before_counts() -> None:
    data = _data()
    data["flows"]["triage-flow"] = [{"use": "triage"}]
    data["flows"]["build"][0] = {"type": "subflow", "run": "triage-flow"}
    WorkflowSpec.model_validate(data)


@pytest.mark.parametrize(
    "triage, message",
    [
        ({"type": "exec", "cmd": "t", "outputs": [{"name": "fix.tasks", "optional": True}]}, "optional"),
        ({"type": "exec", "cmd": "t", "outputs": [{"name": "fix.tasks", "enum": ["a"]}]}, "shape of its own"),
    ],
)
def test_a_from_with_another_shape_is_refused(triage: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        WorkflowSpec.model_validate(_data(triage=triage))


@pytest.mark.parametrize(
    "change, message",
    [
        ({"into": "fix.tasks"}, "into: 'fix.tasks' is an output a module declares"),
        ({"into": "task.created"}, "reserved"),
        ({"into": None}, "requires 'id', 'from', and 'into'"),
        ({"use": "after"}, "takes no use"),
        ({"on_fail": {"goto": "file-fixes", "max": 1}}, "takes no on_fail"),
    ],
)
def test_a_malformed_file_tasks_step_is_refused(change: dict[str, Any], message: str) -> None:
    data = _data()
    data["flows"]["build"][1].update(change)
    with pytest.raises(ValidationError, match=message):
        WorkflowSpec.model_validate(data)


def test_only_a_file_tasks_step_takes_from_into_and_labels() -> None:
    data = _data()
    data["flows"]["build"][2]["into"] = "x.y"
    with pytest.raises(ValidationError, match="only a file-tasks step"):
        WorkflowSpec.model_validate(data)


def test_dop_validate_knows_into_and_counts_from_as_read(tmp_path: Path) -> None:
    report = validate_workflow(WorkflowSpec.model_validate(_data(labels=["from:{{task.id}}"])), tmp_path)
    assert report.errors == []
    assert report.warnings == []
    report = validate_workflow(WorkflowSpec.model_validate(_data(labels=["{{nope.x}}"])), tmp_path)
    assert any("labels" in w and "nope.x" in w for w in report.warnings)


# ------------------------------------------------------------------ AC #2 and #4: the run


def _runner(drafts: Any, calls: list[str] | None = None) -> Any:
    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if calls is not None:
            calls.append(cmd)
        if cmd == "triage":
            return ExecResult(0, stdout="```json\n" + json.dumps({"fix.tasks": drafts}) + "\n```")
        return ExecResult(0)

    return runner


def _board(tmp_path: Path) -> FakeTaskProvider:
    return FakeTaskProvider([{"id": "TASK-1", "title": "build", "status": "ready"}])


def _engine(tmp_path: Path, wf: WorkflowSpec, tasks: Any, runner: Any) -> StepEngine:
    return StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )


def test_a_file_tasks_step_creates_one_task_per_draft_and_delivers_their_ids(tmp_path: Path) -> None:
    board, calls = _board(tmp_path), []
    wf = WorkflowSpec.model_validate(_data(labels=["from:{{task.id}}", "fix"]))
    outcome = asyncio.run(_engine(tmp_path, wf, board, _runner(DRAFTS, calls)).run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert calls == ["triage", "use '[\"TASK-2\", \"TASK-3\"]'"]  # the later step reads fix.created
    first, second = board.get_task("TASK-2"), board.get_task("TASK-3")
    assert first.title == "Fix the parser" and first.status == "todo"
    assert first.labels == ["from:TASK-1", "fix"]
    assert [c.text for c in first.criteria] == ["the last line parses"]
    assert second.status == "ready" and second.labels == ["fix", "from:TASK-1"]
    assert second.dependencies == ["TASK-2", "TASK-1"]  # draft index 0 became the created ID
    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    created = [e for e in events if isinstance(e, TaskCreatedEvent)]
    assert [(e.node_id, e.index, e.created, e.labels_dropped) for e in created] == [
        ("build/file-fixes", 0, "TASK-2", []),
        ("build/file-fixes", 1, "TASK-3", []),
    ]
    done = [e for e in events if isinstance(e, NodeCompletedEvent) and e.node_id == "build/file-fixes"]
    assert done[0].outputs == {"fix.created": ["TASK-2", "TASK-3"]}
    assert "draft 1 -> TASK-3" in format_event(created[1])


def test_an_empty_draft_list_creates_nothing_and_delivers_an_empty_list(tmp_path: Path) -> None:
    board, calls = _board(tmp_path), []
    wf = WorkflowSpec.model_validate(_data())
    outcome = asyncio.run(_engine(tmp_path, wf, board, _runner([], calls)).run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert [t.id for t in board.list_tasks()] == ["TASK-1"]
    assert calls[-1] == "use '[]'"


class _Crash(BaseException):
    """Stands in for the process dying in the middle of the step."""


class _Board:
    """A board that keeps created tasks in memory, drops the label `nolabels` and can crash on a call."""

    name = "mem"

    def __init__(self, crash_on: int | None = None) -> None:
        self.capabilities = {"can_create"}
        self.created: list[TaskSpec] = []
        self.crash_on = crash_on

    def get_task(self, task_id: str) -> Any:
        return Task(id=task_id, title=task_id)

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        if self.crash_on is not None and len(self.created) == self.crash_on:
            raise _Crash()
        self.created.append(spec)
        dropped = [lab for lab in spec.labels if lab == "nolabels"]
        task = Task(id=f"NEW-{len(self.created)}", title=spec.title, labels=[x for x in spec.labels if x not in dropped])
        return CreatedTask(task=task, labels_dropped=dropped)

    def set_status(self, *args: Any, **kwargs: Any) -> None:
        pass

    def edit_labels(self, *args: Any) -> None:
        pass


def test_a_resume_does_not_create_a_draft_twice(tmp_path: Path) -> None:
    drafts = [{"title": "a"}, {"title": "b", "dependencies": [0]}, {"title": "c"}]
    wf = WorkflowSpec.model_validate(_data(labels=["nolabels"]))
    crashing = _Board(crash_on=1)
    with pytest.raises(_Crash):
        asyncio.run(_engine(tmp_path, wf, crashing, _runner(drafts)).run(only_task="TASK-1"))
    assert [s.title for s in crashing.created] == ["a"]

    board, calls = _Board(), []
    outcome = asyncio.run(_engine(tmp_path, wf, board, _runner(drafts, calls)).run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    assert [s.title for s in board.created] == ["b", "c"]  # draft 0 is not created again
    assert board.created[0].dependencies == ["NEW-1"]  # the journaled ID of draft 0
    assert calls == ["use '[\"NEW-1\", \"NEW-1\", \"NEW-2\"]'"]  # triage replays from the journal
    events = EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
    created = [(e.index, e.created, e.labels_dropped) for e in events if isinstance(e, TaskCreatedEvent)]
    assert created == [(0, "NEW-1", ["nolabels"]), (1, "NEW-1", ["nolabels"]), (2, "NEW-2", ["nolabels"])]


def test_a_refused_board_write_fails_the_run_naming_the_draft(tmp_path: Path) -> None:
    class Refusing(_Board):
        def create_task(self, spec: TaskSpec) -> CreatedTask:
            raise RuntimeError("board is read-only")

    wf = WorkflowSpec.model_validate(_data())
    outcome = asyncio.run(_engine(tmp_path, wf, Refusing(), _runner(DRAFTS)).run(only_task="TASK-1"))
    assert not outcome.ok
    assert "creating draft 0 ('Fix the parser') failed: board is read-only" in (outcome.error or "")


def test_a_provider_without_can_create_fails_the_step(tmp_path: Path) -> None:
    board = _Board()
    board.capabilities = set()
    outcome = asyncio.run(
        _engine(tmp_path, WorkflowSpec.model_validate(_data()), board, _runner(DRAFTS)).run(only_task="TASK-1")
    )
    assert not outcome.ok and "cannot create tasks" in (outcome.error or "")


def test_extract_outputs_refuses_invalid_drafts_from_an_exec_node(tmp_path: Path) -> None:
    from dopflow.engine import extract_outputs

    text = "```json\n" + json.dumps({"fix.tasks": [{"title": "a", "dependencies": [3]}]}) + "\n```"
    with pytest.raises(OutputError, match="earlier draft"):
        extract_outputs(text, ["fix.tasks"], shapes={"fix.tasks": TASK_DRAFTS})


# ------------------------------------------------------------------ dop plan and dop diagram


def test_dop_plan_and_dop_diagram_show_the_step_with_from_and_into(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_data(labels=["fix"]))
    step = next(s for s in build_plan(wf).steps if s.step_id == "file-fixes")
    assert (step.node_type, step.reads, step.outputs, step.labels) == ("file-tasks", "fix.tasks", ["fix.created"], ["fix"])
    mermaid = to_mermaid(wf)
    assert 'build__file_fixes{{"file-fixes (file-tasks)<br/>from: fix.tasks<br/>into: fix.created' in mermaid

    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(_data(labels=["fix"])), encoding="utf-8")
    res = CliRunner().invoke(app, ["plan", str(path)], env={"COLUMNS": "400"})
    assert res.exit_code == 0, res.output
    assert "file-tasks" in res.output and "from: fix.tasks -> into: fix.created" in res.output
