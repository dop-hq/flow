"""`in` conditions, label-gated steps, and a findings loop per declared findings output."""

import asyncio
import json
from pathlib import Path
from typing import Any

from test_task_transitions import FakeTasks

from dopflow.engine import ExecResult, StepEngine, build_plan, eval_when
from dopflow.schema import WorkflowSpec, load_workflow
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]
CTX = {"task": {"labels": ["security", "x"], "id": "T"}, "empty": []}


def test_in_operator_on_list_values() -> None:
    assert eval_when("'security' in task.labels", CTX)
    assert not eval_when("'docs' in task.labels", CTX)
    assert not eval_when("'docs' in task.missing", CTX)
    assert not eval_when("'a' in empty", CTX)
    assert eval_when('"x" in task.labels', CTX)


def test_in_operator_combines_with_and_or_not() -> None:
    assert eval_when("'security' in task.labels and task.id == 'T'", CTX)
    assert not eval_when("'security' in task.labels and task.id == 'U'", CTX)
    assert eval_when("'docs' in task.labels or 'x' in task.labels", CTX)
    assert eval_when("not 'docs' in task.labels", CTX)
    assert not eval_when("not 'security' in task.labels", CTX)


def _wf(when: str | None) -> WorkflowSpec:
    sec: dict[str, Any] = {
        "use": "sec",
        "on_findings": {"goto": "impl", "max": 3, "min_severity": "medium", "stop_on_stagnation": True},
    }
    if when:
        sec["when"] = when
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
                "sec": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {
                        "use": "review",
                        "on_findings": {"goto": "impl", "max": 3, "min_severity": "medium"},
                    },
                    sec,
                ]
            },
        }
    )


def _run(
    tmp_path: Path, wf: WorkflowSpec, labels: list[str], sec: list[list[dict[str, Any]]], rev: list[list[dict[str, Any]]]
) -> list[str]:
    calls: list[str] = []
    secs, revs = list(sec), list(rev)
    tasks = FakeTasks()
    tasks.task.labels = labels

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        queue = {"sec": secs, "rev": revs}.get(cmd)
        if queue is not None:
            body = json.dumps({"findings": queue.pop(0) if queue else []})
            return ExecResult(0, stdout="```json\n" + body + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    asyncio.run(engine.run(only_task="TASK-1"))
    return calls


def test_label_condition_runs_step_only_for_labelled_tasks(tmp_path: Path) -> None:
    wf = _wf("'security' in task.labels")
    assert "sec" in _run(tmp_path / "a", wf, ["security"], [[]], [[]])
    assert "sec" not in _run(tmp_path / "b", wf, ["docs"], [[]], [[]])


def test_each_findings_module_loops_on_its_own_findings(tmp_path: Path) -> None:
    high = [{"severity": "high", "body": "bad"}]
    # security finds one problem, implement runs again, security is then clean; review stays clean
    calls = _run(tmp_path / "a", _wf(None), [], [high, []], [[], []])
    assert calls == ["impl", "rev", "sec", "impl", "rev", "sec"]
    # review findings loop as before, security's empty output does not interfere
    calls = _run(tmp_path / "b", _wf(None), [], [[], []], [high, []])
    assert calls == ["impl", "rev", "impl", "rev", "sec"]


def test_security_review_module_is_gated_in_dopflow_yaml() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    step = next(s for s in wf.flows["build"] if s.use == "security-review")
    assert step.when == "'security' in task.labels"
    assert step.on_findings is not None and step.on_findings.goto == "implement"
    mod = wf.modules["security-review"]
    assert mod.access == "read-only"
    assert mod.prompt == "prompts/security-review.md"
    assert (REPO / "prompts/security-review.md").is_file()
    planned = next(p for p in build_plan(wf).steps if p.module == "security-review")
    assert planned.when == "'security' in task.labels"
    assert any(e.startswith("on_findings->implement") for e in planned.edges)
