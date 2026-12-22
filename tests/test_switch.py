"""A `switch` step runs the case flow for the value of an enum output and continues with the next step."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dopflow.diagram import to_mermaid
from dopflow.engine import StepEngine, build_plan
from dopflow.engine.nodes import ExecResult
from dopflow.journal import EventJournal, NodeStartedEvent, SwitchTakenEvent, format_event
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider
from dopflow.validation import validate_workflow


def _switch_workflow(
    *,
    cases: dict[str, str] | None = None,
    default: str | None = None,
    when: str | None = None,
    pick_outputs: list[Any] | None = None,
    extra_step_fields: dict[str, Any] | None = None,
    extra_modules: dict[str, Any] | None = None,
    put_pick_after: bool = False,
) -> dict[str, Any]:
    switch_step: dict[str, Any] = {
        "id": "route",
        "type": "switch",
        "by": "build.path",
        "cases": {"as-written": "planned", "reviewed": "planned", "one-agent": "one"} if cases is None else cases,
    }
    if default is not None:
        switch_step["default"] = default
    if when is not None:
        switch_step["when"] = when
    if extra_step_fields:
        switch_step.update(extra_step_fields)

    modules: dict[str, Any] = {
        "pick": {
            "type": "exec",
            "cmd": "pick",
            "outputs": pick_outputs
            if pick_outputs is not None
            else [{"name": "build.path", "enum": ["as-written", "reviewed", "one-agent"]}],
        },
        "plan": {"type": "exec", "cmd": "plan", "outputs": ["build.note"]},
        "implement": {"type": "exec", "cmd": "implement {{build.note}}"},
        "one-build": {"type": "exec", "cmd": "one-build", "outputs": ["build.note"]},
        "commit": {"type": "exec", "cmd": "commit {{build.note}}"},
    }
    if extra_modules:
        modules.update(extra_modules)

    unit_steps: list[dict[str, Any]] = (
        [switch_step, {"use": "pick"}, {"use": "commit"}]
        if put_pick_after
        else [{"use": "pick"}, switch_step, {"use": "commit"}]
    )
    return {
        "name": "switch-demo",
        "entry": "unit",
        "modules": modules,
        "flows": {
            "unit": unit_steps,
            "planned": [{"use": "plan"}, {"use": "implement"}],
            "one": [{"use": "one-build"}],
        },
    }


# ------------------------------------------------------------------ validation


def test_switch_validation_accepts_full_cases_and_default_fallback(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_switch_workflow())
    report = validate_workflow(wf, tmp_path)
    assert report.errors == []
    assert report.warnings == []

    wf_default = WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}, default="planned"))
    report_default = validate_workflow(wf_default, tmp_path)
    assert report_default.errors == []
    assert report_default.warnings == []


def test_switch_validation_rejects_non_enum_or_mixed_enum_or_optional_by() -> None:
    with pytest.raises(ValidationError, match="enum output"):
        WorkflowSpec.model_validate(_switch_workflow(pick_outputs=["build.path"]))

    with pytest.raises(ValidationError, match="enum output"):
        WorkflowSpec.model_validate(
            _switch_workflow(extra_modules={"other": {"type": "exec", "cmd": "x", "outputs": ["build.path"]}})
        )

    with pytest.raises(ValidationError, match="optional output"):
        WorkflowSpec.model_validate(
            _switch_workflow(
                pick_outputs=[{"name": "build.path", "enum": ["as-written", "reviewed", "one-agent"], "optional": True}]
            )
        )


def test_switch_validation_rejects_unproduced_by_unknown_case_missing_case_and_unknown_flow() -> None:
    with pytest.raises(ValidationError, match="no step before it"):
        WorkflowSpec.model_validate(_switch_workflow(put_pick_after=True))

    with pytest.raises(ValidationError, match="not among the values"):
        WorkflowSpec.model_validate(
            _switch_workflow(cases={"as-written": "planned", "reviewed": "planned", "typo": "one"}, default="planned")
        )

    with pytest.raises(ValidationError, match="without a case and has no default"):
        WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}))

    with pytest.raises(ValidationError, match="unknown flow 'missing'"):
        WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "missing"}, default="planned"))

    with pytest.raises(ValidationError, match="unknown flow 'missing'"):
        WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}, default="missing"))


def test_switch_validation_rejects_disallowed_keys() -> None:
    with pytest.raises(ValidationError, match="takes no run"):
        WorkflowSpec.model_validate(_switch_workflow(extra_step_fields={"run": "planned"}))

    with pytest.raises(ValidationError, match="only a switch step"):
        WorkflowSpec.model_validate(
            {
                "name": "bad",
                "entry": "unit",
                "modules": {"a": {"type": "exec", "cmd": "true"}},
                "flows": {"unit": [{"use": "a", "by": "x"}]},
            }
        )


def test_switch_validation_warns_on_unreachable_default(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_switch_workflow(default="planned"))
    report = validate_workflow(wf, tmp_path)
    assert report.errors == []
    assert len(report.warnings) == 1
    assert "never reached" in report.warnings[0]


# ------------------------------------------------------------------ execution, journal and resume


def _run_engine(
    tmp_path: Path,
    wf: WorkflowSpec,
    exec_fn: Any,
    *,
    resume_run_id: str | None = None,
) -> tuple[bool, Path, str]:
    runs_dir = tmp_path / "runs"
    tasks = FakeTaskProvider([Task(id="T-1", title="Test task", status="ready")])
    ws = FakeWorkspaceProvider(tmp_path / "repo")
    engine = StepEngine(
        workflow=wf,
        workflow_dir=tmp_path,
        tasks=tasks,
        workspace=ws,
        runs_dir=runs_dir,
        exec_runner=exec_fn,
    )
    if resume_run_id is not None:
        summary = asyncio.run(engine.run(only_task="T-1", run_id=resume_run_id))
    else:
        summary = asyncio.run(engine.run(only_task="T-1"))
    return summary.ok, runs_dir, summary.run_id


@pytest.mark.parametrize(
    ("chosen", "expected_cmds"),
    [
        ("one-agent", ["pick", "one-build", "commit from-one"]),
        ("reviewed", ["pick", "plan", "implement from-plan", "commit from-plan"]),
    ],
)
def test_switch_runs_matching_case_or_default_and_passes_outputs_to_next_step(
    tmp_path: Path, chosen: str, expected_cmds: list[str]
) -> None:
    wf = WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}, default="planned"))
    seen: list[str] = []

    async def _exec(cmd: str, _cwd: Path, _env: dict[str, str], _timeout: int | None = None) -> ExecResult:
        seen.append(cmd)
        if cmd == "pick":
            return ExecResult(0, json.dumps({"build.path": chosen}), "")
        if cmd == "plan":
            return ExecResult(0, json.dumps({"build.note": "from-plan"}), "")
        if cmd == "one-build":
            return ExecResult(0, json.dumps({"build.note": "from-one"}), "")
        return ExecResult(0, "", "")

    ok, runs_dir, run_id = _run_engine(tmp_path, wf, _exec)
    assert ok is True
    assert seen == expected_cmds

    events = EventJournal(runs_dir / run_id).read_events()
    switches = [ev for ev in events if isinstance(ev, SwitchTakenEvent)]
    assert len(switches) == 1
    sw = switches[0]
    expected_target = "one" if chosen == "one-agent" else "planned"
    assert (sw.node_id, sw.flow, sw.step_id, sw.by, sw.value, sw.target) == (
        "unit/route",
        "unit",
        "route",
        "build.path",
        chosen,
        expected_target,
    )
    # switch_taken is journaled before the target flow's first node_started
    sw_idx = events.index(sw)
    first_case_node = next(
        i for i, ev in enumerate(events) if isinstance(ev, NodeStartedEvent) and ev.flow == expected_target
    )
    assert sw_idx < first_case_node
    assert f"unit/route switch build.path={chosen!r} -> {expected_target}" in format_event(sw)


def test_switch_when_false_skips_whole_switch(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        _switch_workflow(
            cases={"one-agent": "one"},
            default="planned",
            when="build.path == 'one-agent'",
            extra_modules={"commit": {"type": "exec", "cmd": "commit"}},
        )
    )
    seen: list[str] = []

    async def _exec(cmd: str, _cwd: Path, _env: dict[str, str], _timeout: int | None = None) -> ExecResult:
        seen.append(cmd)
        if cmd == "pick":
            return ExecResult(0, json.dumps({"build.path": "reviewed"}), "")
        return ExecResult(0, "", "")

    ok, runs_dir, run_id = _run_engine(tmp_path, wf, _exec)
    assert ok is True
    assert seen == ["pick", "commit"]
    events = EventJournal(runs_dir / run_id).read_events()
    assert [ev for ev in events if isinstance(ev, SwitchTakenEvent)] == []


def test_switch_fails_when_by_was_never_produced(tmp_path: Path) -> None:
    data = _switch_workflow(cases={"one-agent": "one"}, default="planned")
    data["flows"]["unit"][0]["when"] = "false"
    wf = WorkflowSpec.model_validate(data)

    async def _exec(cmd: str, _cwd: Path, _env: dict[str, str], _timeout: int | None = None) -> ExecResult:
        return ExecResult(0, "", "")

    ok, runs_dir, run_id = _run_engine(tmp_path, wf, _exec)
    assert ok is False
    events = EventJournal(runs_dir / run_id).read_events()
    assert any("which no node has produced" in (getattr(ev, "error", None) or "") for ev in events)


def test_switch_resume_continues_in_journaled_case_flow_without_duplicating_event(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}, default="planned"))
    runs_dir = tmp_path / "runs"
    seen_first: list[str] = []

    class _Crash(RuntimeError):
        pass

    async def _exec_crash(cmd: str, _cwd: Path, _env: dict[str, str], _timeout: int | None = None) -> ExecResult:
        seen_first.append(cmd)
        if cmd == "pick":
            return ExecResult(0, json.dumps({"build.path": "reviewed"}), "")
        if cmd == "plan":
            return ExecResult(0, json.dumps({"build.note": "from-plan"}), "")
        if cmd == "implement from-plan":
            raise _Crash("interrupted inside case flow")
        return ExecResult(0, "", "")

    tasks = FakeTaskProvider([Task(id="T-1", title="Test task", status="ready")])
    ws = FakeWorkspaceProvider(tmp_path / "repo")
    engine1 = StepEngine(
        workflow=wf,
        workflow_dir=tmp_path,
        tasks=tasks,
        workspace=ws,
        runs_dir=runs_dir,
        exec_runner=_exec_crash,
    )
    with pytest.raises(_Crash):
        asyncio.run(engine1.run(only_task="T-1"))

    run_id = next(runs_dir.iterdir()).name
    assert seen_first == ["pick", "plan", "implement from-plan"]

    seen_second: list[str] = []

    async def _exec_finish(cmd: str, _cwd: Path, _env: dict[str, str], _timeout: int | None = None) -> ExecResult:
        seen_second.append(cmd)
        return ExecResult(0, "", "")

    engine2 = StepEngine(
        workflow=wf,
        workflow_dir=tmp_path,
        tasks=tasks,
        workspace=ws,
        runs_dir=runs_dir,
        exec_runner=_exec_finish,
    )
    summary = asyncio.run(engine2.run(only_task="T-1", run_id=run_id))
    assert summary.ok is True
    assert seen_second == ["implement from-plan", "commit from-plan"]

    events = EventJournal(runs_dir / run_id).read_events()
    switches = [ev for ev in events if isinstance(ev, SwitchTakenEvent)]
    assert len(switches) == 1
    assert switches[0].target == "planned"


# ------------------------------------------------------------------ plan and diagram


def test_plan_and_mermaid_include_switch_and_its_case_flows(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(_switch_workflow(cases={"one-agent": "one"}, default="planned"))
    plan = build_plan(wf, workflow_dir=tmp_path)
    steps = [(s.flow, s.step_id, s.node_type) for s in plan.steps]
    assert ("unit", "route", "switch") in steps
    assert ("one", "one-build", "exec") in steps
    assert ("planned", "plan", "exec") in steps

    mmd = to_mermaid(wf)
    assert 'unit__route{"route (switch: build.path)"}' in mmd
    assert 'unit__route -. "one-agent" .-> one__one_build' in mmd
    assert 'unit__route -. "default" .-> planned__plan' in mmd
