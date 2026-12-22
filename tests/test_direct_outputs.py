"""Every declared output is readable directly: `{{<key>}}` in prompts and exec commands, `<key>` in
`when:` and `edge.when:`, with the latest delivered attempt winning; `history.<key>` keeps every
attempt. An unproduced declared output renders empty and fails a condition that evaluates it (P3)."""

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_task_transitions import FakeTasks

import dopflow.engine
from dopflow.engine import ExecResult, StepEngine, eval_when
from dopflow.engine.context import UnproducedOutput, _task_context, render_template
from dopflow.journal import EventJournal
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


def _json(outputs: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(outputs) + "\n```"


def _engine(tmp_path: Path, wf: WorkflowSpec, runner: Any, tasks: FakeTasks | None = None) -> StepEngine:
    return StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )


# ------------------------------------------------------------------ AC #1 and #4: latest attempt wins, absent clears


def _diagnosis_wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "diag": {
                    "type": "exec",
                    "cmd": "diag",
                    "outputs": ["diagnosis.verdict", {"name": "diagnosis.note", "optional": True}],
                },
                "check": {"type": "exec", "cmd": "check {{diagnosis.verdict}} {{diagnosis.note}}"},
                "escalate": {
                    "type": "exec",
                    "cmd": "escalate {{diagnosis.verdict}} {{diagnosis.note}} {{history.diagnosis.verdict}}",
                },
                "fix": {"type": "exec", "cmd": "fix"},
            },
            "flows": {
                "build": [
                    {"use": "diag"},
                    {"use": "check", "on_fail": {"goto": "diag", "max": 1, "when": "diagnosis.verdict == 'fix'"}},
                    {"use": "escalate", "when": "diagnosis.verdict == 'escalate'"},
                    {"use": "fix", "when": "diagnosis.verdict == 'fix'"},
                ]
            },
        }
    )


def _diagnosis_runner(calls: list[str], crash_on_escalate: list[bool]) -> Any:
    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "diag":
            if calls.count("diag") == 1:
                return ExecResult(0, stdout=_json({"diagnosis.verdict": "fix", "diagnosis.note": "n1"}))
            return ExecResult(0, stdout=_json({"diagnosis.verdict": "escalate"}))
        if cmd.startswith("check"):
            return ExecResult(1 if sum(c.startswith("check") for c in calls) == 1 else 0, stderr="red")
        if cmd.startswith("escalate") and crash_on_escalate and crash_on_escalate.pop():
            raise RuntimeError("simulated process crash")
        return ExecResult(0)

    return runner


def _history_arg(cmd: str) -> list[Any]:
    """The shell-quoted `{{history.diagnosis.verdict}}` argument of the escalate command."""
    return json.loads(shlex.split(cmd)[-1])


def test_every_declared_output_is_direct_in_commands_when_and_edges_and_the_latest_wins(tmp_path: Path) -> None:
    calls: list[str] = []
    outcome = asyncio.run(_engine(tmp_path, _diagnosis_wf(), _diagnosis_runner(calls, [])).run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    # attempt 1 of diag delivered the note; attempt 2 left the optional note out, so it is gone
    assert calls[:4] == ["diag", "check fix n1", "diag", "check escalate "]
    assert calls[4].startswith("escalate escalate  ")
    assert "fix" not in calls  # the edge and both when: read diagnosis.verdict
    history = _history_arg(calls[4])
    assert [(e["attempt"], e["value"]) for e in history] == [(1, "fix"), (2, "escalate")]


def test_an_absent_optional_output_stays_cleared_after_a_crash_resume_replay(tmp_path: Path) -> None:
    calls: list[str] = []
    engine = _engine(tmp_path, _diagnosis_wf(), _diagnosis_runner(calls, [True]))
    with pytest.raises(RuntimeError, match="simulated process crash"):
        asyncio.run(engine.run(only_task="TASK-1"))
    assert calls[-1].startswith("escalate escalate  ")
    calls.clear()
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok and outcome.resumed, outcome.error
    # diag and check replay from the journal; escalate runs live with the replayed outputs
    assert len(calls) == 1 and calls[0].startswith("escalate escalate  ")
    replay = EventJournal(outcome.events_path.parent).replay_log()
    diag = next(recs for key, recs in replay.executions.items() if "build/diag" in key)
    assert [r.absent for r in diag] == [[], ["diagnosis.note"]]


def test_a_prompt_renders_a_declared_output_directly() -> None:
    ctx = _task_context(Task(id="T-1", title="t"), fresh=True, outputs={"security.findings": [{"body": "x"}]})
    assert render_template("{{security.findings}}", ctx) == '[{"body": "x"}]'
    assert "outputs" not in ctx


# ------------------------------------------------------------------ AC #2: engine sections win


def test_context_outputs_is_gone() -> None:
    assert not hasattr(dopflow.engine, "CONTEXT_OUTPUTS")
    assert not hasattr(dopflow.engine.context, "CONTEXT_OUTPUTS")


def test_engine_sections_win_over_delivered_outputs() -> None:
    task = Task(id="T-1", title="real title")
    ctx = _task_context(
        task,
        fresh=True,
        outputs={
            "task.park": {"reason": "r", "kind": "question"},
            "failure.node": "build/x",
            "failure.error": "boom",
            "diff.touches_tests": 1,
        },
    )
    assert ctx["task"]["id"] == "T-1" and ctx["task"]["title"] == "real title"
    assert render_template("{{failure.node}}: {{failure.error}}", ctx) == "build/x: boom"
    assert ctx["diff"]["touches_tests"] is True
    empty = _task_context(task, fresh=True, outputs={})
    assert render_template("[{{failure.node}}][{{failure.error}}][{{diff.touches_tests}}]", empty) == "[][][False]"


def test_task_stays_intact_in_the_parked_comment_after_a_node_delivers_task_park(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "name": "park",
            "tasks": {
                "provider": "yaml",
                "transitions": {
                    "parked": {"to": "todo", "comment": "{{task.id}} {{task.title}}: {{transition.reason}}"}
                },
            },
            "modules": {"impl": {"type": "exec", "cmd": "impl", "outputs": ["task.park"]}},
            "flows": {"build": [{"use": "impl"}]},
        }
    )

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0, stdout=_json({"task.park": {"reason": "which API?", "kind": "question"}}))

    tasks = FakeTasks()
    outcome = asyncio.run(_engine(tmp_path, wf, runner, tasks).run(only_task="TASK-1"))
    assert outcome.task_park is not None
    title = tasks.get_task("TASK-1").title
    assert ("comment", f"TASK-1 {title}: which API?") in tasks.writes


# ------------------------------------------------------------------ AC #3: unproduced outputs


def test_an_unproduced_declared_output_renders_empty() -> None:
    ctx = _task_context(Task(id="T-1", title="t"), fresh=True, outputs={})
    assert render_template("[{{security.findings}}]", ctx) == "[]"


def test_eval_when_fails_on_an_unproduced_output_and_short_circuits() -> None:
    ctx = _task_context(Task(id="T-1", title="t", labels=["x"]), fresh=True, outputs={})
    unproduced = {"diagnosis.verdict"}
    with pytest.raises(UnproducedOutput) as exc:
        eval_when("diagnosis.verdict == 'escalate'", ctx, unproduced=unproduced)
    assert exc.value.key == "diagnosis.verdict"
    with pytest.raises(UnproducedOutput):
        eval_when("not diagnosis.verdict.reason", ctx, unproduced=unproduced)
    assert eval_when("'hard' in task.labels and diagnosis.verdict == 'escalate'", ctx, unproduced=unproduced) is False
    assert eval_when("'x' in task.labels or diagnosis.verdict == 'escalate'", ctx, unproduced=unproduced) is True
    assert eval_when("task.meta.anything == 'a'", ctx, unproduced=unproduced) is False  # task fields stay None


def _security_wf(step: dict[str, Any]) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "sec": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
                "show": {"type": "exec", "cmd": "show [{{security.findings}}]"},
                "verify": {"type": "exec", "cmd": "verify", "outputs": ["verify.has_new_reds"]},
                "repair": {"type": "exec", "cmd": "repair"},
                "after": {"type": "exec", "cmd": "after"},
            },
            "flows": {
                "build": [
                    {"use": "sec", "when": "'security' in task.labels"},
                    {"use": "show"},
                    step,
                ]
            },
        }
    )


def _run_calls(tmp_path: Path, wf: WorkflowSpec, *, verify_code: int = 0) -> tuple[Any, list[str]]:
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "verify":
            return ExecResult(verify_code, stderr="crashed")
        return ExecResult(0)

    return asyncio.run(_engine(tmp_path, wf, runner).run(only_task="TASK-1")), calls


def test_a_when_reading_an_unproduced_output_fails_the_flow_naming_step_and_key(tmp_path: Path) -> None:
    outcome, calls = _run_calls(tmp_path, _security_wf({"use": "after", "when": "security.findings"}))
    assert calls == ["show []"]
    assert not outcome.ok
    assert "step 'after'" in (outcome.error or "") and "'security.findings'" in (outcome.error or "")


def test_a_guarded_when_skips_the_unproduced_right_hand_side(tmp_path: Path) -> None:
    wf = _security_wf({"use": "after", "when": "'security' in task.labels and security.findings"})
    outcome, calls = _run_calls(tmp_path, wf)
    assert outcome.ok, outcome.error
    assert calls == ["show []"]
    outcome, calls = _run_calls(tmp_path / "or", _security_wf({"use": "after", "when": "run.fresh or security.findings"}))
    assert outcome.ok, outcome.error
    assert calls == ["show []", "after"]


def test_an_edge_reading_an_unproduced_output_fails_the_flow_naming_the_edge_and_key(tmp_path: Path) -> None:
    wf = _security_wf({"use": "verify", "on_fail": {"call": "repair", "when": "verify.has_new_reds", "max": 1}})
    outcome, calls = _run_calls(tmp_path, wf, verify_code=1)
    assert "repair" not in calls
    assert not outcome.ok
    assert "on_fail.when" in (outcome.error or "") and "'verify.has_new_reds'" in (outcome.error or "")
    # the node's own error stays in the run's error beside the condition's
    assert "node build/verify failed" in (outcome.error or "") and "crashed" in (outcome.error or "")


# ------------------------------------------------------------------ AC #5: reserved prefixes and shapes


def _declaring(*modules: list[Any]) -> dict[str, Any]:
    return {
        "name": "t",
        "modules": {f"m{i}": {"type": "exec", "cmd": "x", "outputs": outs} for i, outs in enumerate(modules)},
        "flows": {"build": [{"use": f"m{i}"} for i in range(len(modules))]},
    }


@pytest.mark.parametrize(
    "key",
    ["task.manifest", "unit.handback", "failure.node", "diff.extra", "history.x", "run.id", "milestone",
     "output.x", "outputs.x", "transition.reason", "attempt.number", "base.ref", "lane.branch", "snapshots.x"],
)
def test_a_declared_output_under_a_reserved_prefix_is_rejected(key: str) -> None:
    with pytest.raises(ValidationError, match=f"output '{key}'.*reserved"):
        WorkflowSpec.model_validate(_declaring([key]))


@pytest.mark.parametrize("key", ["task.park", "diff.files", "diff.lines", "diff.touches_tests"])
def test_the_engine_defined_outputs_under_reserved_prefixes_stay_allowed(key: str) -> None:
    WorkflowSpec.model_validate(_declaring([key]))


def test_conflicting_output_shapes_are_rejected() -> None:
    with pytest.raises(ValidationError, match="'foo'.*'foo.bar'"):
        WorkflowSpec.model_validate(_declaring(["foo"], ["foo.bar"]))
    WorkflowSpec.model_validate(_declaring(["review.findings"], ["review.findings", "review.summary"]))


@pytest.mark.parametrize("key", ["a..b", ".a", "a.", "a b", "a.{x}"])
def test_a_malformed_output_name_is_rejected(key: str) -> None:
    with pytest.raises(ValidationError, match="output name"):
        WorkflowSpec.model_validate(_declaring([key]))
