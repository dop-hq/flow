"""`residual_findings`: findings no review loop acted on go to the board as one note."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from test_task_transitions import FakeTasks
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, ResidualNotePostedEvent
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]


def _wf(residual: str | None = None, exhausted: str = "pass") -> WorkflowSpec:
    review: dict[str, Any] = {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]}
    if residual is not None:
        review["residual_findings"] = residual
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {"impl": {"type": "exec", "cmd": "impl"}, "review": review},
            "flows": {
                "build": [
                    {"use": "impl"},
                    {
                        "use": "review",
                        "on_findings": {
                            "goto": "impl",
                            "max": 1,
                            "min_severity": "medium",
                            "exhausted": exhausted,
                        },
                    },
                ]
            },
        }
    )


def _run(
    tmp_path: Path,
    wf: WorkflowSpec,
    tasks: FakeTasks,
    reviews: list[list[dict[str, Any]]],
    **kw: Any,
) -> Any:
    queue = list(reviews)

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "rev":
            return ExecResult(
                0, stdout="```json\n" + json.dumps({"findings": queue.pop(0)}) + "\n```"
            )
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    return asyncio.run(engine.run(only_task="TASK-1", **kw))


def _comments(tasks: FakeTasks) -> list[str]:
    return [w[1] for w in tasks.writes if w[0] == "comment"]


def _f(sev: str, body: str, file: str = "a.py") -> dict[str, Any]:
    return {"severity": sev, "file": file, "body": body}


def test_findings_below_threshold_post_one_note(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(tmp_path, _wf(), tasks, [[_f("low", "nit one"), _f("low", "missing test", "t.py")]])
    assert out.ok, out.error
    comments = _comments(tasks)
    assert len(comments) == 1
    assert "[low] a.py nit one" in comments[0] and "[low] t.py missing test" in comments[0]


def test_non_actionable_high_finding_skips_loop_and_posts_residual_note(tmp_path: Path) -> None:
    tasks = FakeTasks()
    finding = {**_f("high", "verify after landing"), "actionable": False}
    out = _run(tmp_path, _wf(), tasks, [[finding]])
    assert out.ok, out.error
    comments = _comments(tasks)
    assert len(comments) == 1
    assert "[high] a.py verify after landing" in comments[0]


def test_findings_open_at_exhausted_pass_are_listed(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(
        tmp_path,
        _wf(),
        tasks,
        [[_f("high", "still broken")], [_f("high", "still broken"), _f("low", "nit")]],
    )
    assert out.ok, out.error
    comments = _comments(tasks)
    assert len(comments) == 1
    assert "[high] a.py still broken" in comments[0] and "[low] a.py nit" in comments[0]


def test_no_note_when_ignored_clean_or_provider_cannot_comment(tmp_path: Path) -> None:
    ignored = FakeTasks()
    assert _run(tmp_path / "a", _wf("ignore"), ignored, [[_f("low", "x")]]).ok
    assert _comments(ignored) == []
    clean = FakeTasks()
    assert _run(tmp_path / "b", _wf(), clean, [[]]).ok
    assert _comments(clean) == []
    mute = FakeTasks()
    mute.capabilities = set()
    assert _run(tmp_path / "c", _wf(), mute, [[_f("low", "x")]]).ok
    assert _comments(mute) == []


def test_note_is_journaled_and_not_posted_again_on_resume(tmp_path: Path) -> None:
    tasks = FakeTasks()
    out = _run(tmp_path, _wf(), tasks, [[_f("low", "x")]])
    events = EventJournal(out.events_path.parent).read_events()
    assert [e.count for e in events if isinstance(e, ResidualNotePostedEvent)] == [1]
    journal = EventJournal(out.events_path.parent)
    engine = StepEngine(
        _wf(), runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path)
    )
    engine._post_residual_note(tasks.task, journal)
    assert len(_comments(tasks)) == 1


def test_dopflow_yaml_sets_note_and_plan_shows_it(tmp_path: Path) -> None:
    from dopflow.schema import load_workflow

    # the board is a private sibling repo that a checkout elsewhere (CI) lacks: an empty one stands in
    checkout = tmp_path / "dopflow"
    checkout.mkdir()
    for entry in REPO.iterdir():
        if not entry.name.startswith(".") and entry.name != "dopflow.yaml":
            (checkout / entry.name).symlink_to(entry)
    workflow = checkout / "dopflow.yaml"
    workflow.write_text((REPO / "dopflow.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    board = tmp_path / "home" / "flow" / ".backlog"
    (board / "tasks").mkdir(parents=True)
    (board / "config.yml").write_text('project_name: "board"\n', encoding="utf-8")

    assert load_workflow(workflow).modules["review"].residual_findings == "note"
    result = CliRunner().invoke(app, ["plan", str(workflow)])
    assert "Residual findings of review: note" in result.output, result.output


def test_a_run_resumed_after_the_review_posts_the_note_once(tmp_path: Path) -> None:
    data = _wf().model_dump(mode="json", exclude_none=True)
    data["modules"]["after"] = {"type": "exec", "cmd": "after"}
    data["flows"]["build"].append({"use": "after"})
    wf = WorkflowSpec.model_validate(data)
    tasks = FakeTasks()
    crash = True

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": [_f("low", "x")]}) + "\n```")
        if cmd == "after" and crash:
            raise KeyboardInterrupt
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(engine.run(only_task="TASK-1"))
    assert _comments(tasks) == []
    crash = False
    out = asyncio.run(engine.run(only_task="TASK-1"))
    assert out.resumed and out.ok, out.error
    comments = _comments(tasks)
    assert len(comments) == 1 and "[low] a.py x" in comments[0]


def test_a_unit_of_several_tasks_posts_the_residual_note_of_each_pass_on_its_own_task(tmp_path: Path) -> None:
    from dopflow.journal import LoopEndedEvent

    tasks = FakeTasks()
    journal = EventJournal(tmp_path / "run")
    for task_id, body in (("T-1", "first"), ("T-2", "second")):
        journal.append(
            LoopEndedEvent(
                node_id="build/review", task_id=task_id, flow="build", step_id="review", attempt=1,
                reason="no_blocking", outcome="pass", residual="note", open_findings=[_f("low", body)],
            )
        )
    engine = StepEngine(_wf(), runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path))
    first, second = tasks.task.model_copy(update={"id": "T-1"}), tasks.task.model_copy(update={"id": "T-2"})
    engine._post_residual_note(first, journal)
    engine._post_residual_note(second, journal)
    engine._post_residual_note(second, journal)  # posted once per task
    bodies = _comments(tasks)
    assert len(bodies) == 2
    assert "first" in bodies[0] and "second" not in bodies[0]
    assert "second" in bodies[1] and "first" not in bodies[1]
