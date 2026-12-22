"""Every attempt journals its starting workspace HEAD and dirty flag, and every exec end event
journals its rendered command and exit code."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
)
from dopflow.protocols import SessionResult, Task, Workspace
from dopflow.report import build_report, render_report
from dopflow.schema import WorkflowSpec
from dopflow.testing.fake_adapter import FakeRunnerAdapter
from dopflow.testing.fake_providers import FakeTaskProvider, FakeWorkspaceProvider


def _workflow(extra_modules: dict[str, Any] | None = None, steps: list[dict[str, Any]] | None = None) -> WorkflowSpec:
    modules: dict[str, Any] = {
        "impl": {"type": "agent", "prompt": "do {{task.id}}"},
        "gate": {"type": "exec", "cmd": "pytest -k {{task.id}}"},
    }
    if extra_modules:
        modules.update(extra_modules)
    flow_steps = steps or [
        {"id": "impl", "use": "impl"},
        {"id": "gate", "use": "gate"},
    ]
    return WorkflowSpec.model_validate(
        {
            "name": "evidence-wf",
            "entry": "build",
            "modules": modules,
            "flows": {"build": flow_steps},
        }
    )


def test_node_started_journals_head_and_dirty_and_exec_end_journals_cmd_and_exit_code(tmp_path: Path) -> None:
    dirty_state = {"dirty": False, "head": "1" * 40}

    def head_fn(_ws: Workspace) -> str | None:
        return dirty_state["head"]

    def dirty_fn(_ws: Workspace) -> bool | None:
        return dirty_state["dirty"]

    ws_provider = FakeWorkspaceProvider(tmp_path / "ws", commits=True, head_fn=head_fn, dirty_fn=dirty_fn)

    async def agent_handler(_req: Any, _on_event: Any) -> SessionResult:
        dirty_state["dirty"] = True
        dirty_state["head"] = "2" * 40
        return SessionResult(ok=True, session_id="s1", text="done")

    adapter = FakeRunnerAdapter(handler=agent_handler)

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=0, stdout="ok\n")

    def harness_factory(_name: str) -> FakeRunnerAdapter:
        return adapter

    tasks = FakeTaskProvider([Task(id="T-1", title="Check evidence")])
    engine = StepEngine(
        _workflow(),
        tasks=tasks,
        workspace=ws_provider,
        harness_factory=harness_factory,
        exec_runner=exec_runner,
        runs_dir=tmp_path / "runs",
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok

    journal = EventJournal(tmp_path / "runs" / outcome.run_id)
    events = journal.read_events()
    started = [ev for ev in events if isinstance(ev, NodeStartedEvent)]
    completed = [ev for ev in events if isinstance(ev, NodeCompletedEvent)]

    assert len(started) == 2
    assert (started[0].node_id, started[0].head, started[0].dirty) == ("build/impl", "1" * 40, False)
    assert (started[1].node_id, started[1].head, started[1].dirty) == ("build/gate", "2" * 40, True)

    assert len(completed) == 2
    # Agent completion has no cmd/exit_code
    assert completed[0].cmd is None and completed[0].exit_code is None
    # Exec completion has rendered command and exit code 0
    assert completed[1].cmd == "pytest -k T-1"
    assert completed[1].exit_code == 0

    # dop report exposes all four fields in JSON and text
    report = build_report(journal)
    attempts = report["tasks"][0]["duration_ms"]["attempts"]
    assert attempts[0]["head"] == "1" * 40 and attempts[0]["dirty"] is False
    assert attempts[1]["head"] == "2" * 40 and attempts[1]["dirty"] is True
    assert attempts[1]["cmd"] == "pytest -k T-1" and attempts[1]["exit_code"] == 0
    text = render_report(report)
    assert f"head {'1' * 12} (clean)" in text
    assert f"head {'2' * 12} (dirty)" in text
    assert "exit 0" in text and "cmd pytest -k T-1" in text


def test_exec_failed_and_output_error_and_park_on_exit_journal_cmd_and_exit_code(tmp_path: Path) -> None:
    # 1. Non-zero exit -> node_failed
    ws = FakeWorkspaceProvider(tmp_path / "ws1", commits=True)

    async def fail_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=2, stderr="boom\n")

    wf_fail = _workflow(steps=[{"id": "gate", "use": "gate"}])
    engine_fail = StepEngine(
        wf_fail,
        tasks=FakeTaskProvider([Task(id="T-2", title="Fail")]),
        workspace=ws,
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=fail_runner,
        runs_dir=tmp_path / "runs1",
    )
    out_fail = asyncio.run(engine_fail.run(only_task="T-2"))
    assert not out_fail.ok
    failed = [
        ev for ev in EventJournal(tmp_path / "runs1" / out_fail.run_id).read_events() if isinstance(ev, NodeFailedEvent)
    ]
    assert len(failed) == 1
    assert failed[0].cmd == "pytest -k T-2"
    assert failed[0].exit_code == 2

    # 2. Exit 0 but missing declared output -> node_failed with exit_code=0
    async def ok_no_output(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=0, stdout="no json\n")

    wf_out = _workflow(
        extra_modules={"check": {"type": "exec", "cmd": "check {{task.id}}", "outputs": ["check.result"]}},
        steps=[{"id": "check", "use": "check"}],
    )
    engine_out = StepEngine(
        wf_out,
        tasks=FakeTaskProvider([Task(id="T-3", title="Missing output")]),
        workspace=ws,
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=ok_no_output,
        runs_dir=tmp_path / "runs2",
    )
    out_missing = asyncio.run(engine_out.run(only_task="T-3"))
    assert not out_missing.ok
    failed_out = [
        ev
        for ev in EventJournal(tmp_path / "runs2" / out_missing.run_id).read_events()
        if isinstance(ev, NodeFailedEvent)
    ]
    assert len(failed_out) == 1
    assert failed_out[0].cmd == "check T-3"
    assert failed_out[0].exit_code == 0

    # 3. park_on_exit -> node_waiting with cmd and exit_code
    async def park_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=75, stderr="quota\n")

    wf_park = _workflow(
        extra_modules={"wait": {"type": "exec", "cmd": "burst {{task.id}}", "park_on_exit": 75}},
        steps=[{"id": "wait", "use": "wait"}],
    )
    engine_park = StepEngine(
        wf_park,
        tasks=FakeTaskProvider([Task(id="T-4", title="Park")]),
        workspace=ws,
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=park_runner,
        runs_dir=tmp_path / "runs3",
    )
    out_park = asyncio.run(engine_park.run(only_task="T-4"))
    assert out_park.parked
    waiting = [
        ev
        for ev in EventJournal(tmp_path / "runs3" / out_park.run_id).read_events()
        if isinstance(ev, NodeWaitingEvent)
    ]
    assert len(waiting) == 1
    assert waiting[0].cmd == "burst T-4"
    assert waiting[0].exit_code == 75


def test_file_tasks_node_started_journals_head_and_dirty(tmp_path: Path) -> None:
    ws = FakeWorkspaceProvider(
        tmp_path / "ws",
        commits=True,
        head_fn=lambda _w: "c" * 40,
        dirty_fn=lambda _w: True,
    )
    tasks = FakeTaskProvider([Task(id="T-1", title="Parent")])
    wf = _workflow(
        extra_modules={
            "plan": {"type": "exec", "cmd": "emit", "outputs": ["plan.drafts"]},
        },
        steps=[
            {"id": "plan", "use": "plan"},
            {"id": "file", "type": "file-tasks", "from": "plan.drafts", "into": "filed.ids"},
        ],
    )

    async def emit_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=0, stdout='```dop-output\n{"plan.drafts": [{"title": "Child"}]}\n```\n')

    engine = StepEngine(
        wf,
        tasks=tasks,
        workspace=ws,
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=emit_runner,
        runs_dir=tmp_path / "runs",
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok
    started = [
        ev
        for ev in EventJournal(tmp_path / "runs" / outcome.run_id).read_events()
        if isinstance(ev, NodeStartedEvent) and ev.node_id == "build/file"
    ]
    assert len(started) == 1
    assert started[0].head == "c" * 40
    assert started[0].dirty is True


def test_workspace_without_commits_omits_head_and_dirty(tmp_path: Path) -> None:
    ws = FakeWorkspaceProvider(tmp_path / "ws", commits=False)

    async def ok_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(returncode=0)

    wf = _workflow(steps=[{"id": "gate", "use": "gate"}])
    engine = StepEngine(
        wf,
        tasks=FakeTaskProvider([Task(id="T-1", title="No git")]),
        workspace=ws,
        harness_factory=lambda _n: FakeRunnerAdapter(),
        exec_runner=ok_runner,
        runs_dir=tmp_path / "runs",
    )
    outcome = asyncio.run(engine.run(only_task="T-1"))
    assert outcome.ok
    started = [
        ev for ev in EventJournal(tmp_path / "runs" / outcome.run_id).read_events() if isinstance(ev, NodeStartedEvent)
    ]
    assert len(started) == 1
    assert started[0].head is None
    assert started[0].dirty is None
