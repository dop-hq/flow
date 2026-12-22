"""An exec module with `interactive: true` gets `dop run`'s terminal when one is attached, and runs
with stdin closed otherwise; `node_started` records which of the two happened."""

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dopflow.engine import ExecResult, StepEngine, default_exec_runner
from dopflow.journal import EventJournal, NodeFailedEvent, NodeSkippedEvent, NodeStartedEvent
from dopflow.schema import ModuleSpec, WorkflowSpec
from dopflow.terminal import Terminal
from dopflow.testing import FakeWorkspaceProvider


def _workflow(interactive: bool = True, on_detached: str = "run") -> WorkflowSpec:
    ask: dict[str, Any] = {"type": "exec", "cmd": "merge-first", "interactive": interactive}
    if on_detached != "run":
        ask["on_detached"] = on_detached
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "interactive-wf",
            "entry": "build",
            "tasks": {"provider": "yaml"},
            "modules": {
                "ask": ask,
                "gate": {"type": "exec", "cmd": "pytest"},
            },
            "flows": {"build": [{"use": "ask"}, {"use": "gate"}]},
        }
    )


def _run(tmp_path: Path, *, terminal: bool, interactive: bool = True) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append((cmd, kwargs))
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: terminal),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    return outcome, calls


def _stdin_of(outcome: Any) -> dict[str, str | None]:
    events = EventJournal(outcome.events_path.parent).read_events()
    return {e.node_id: e.stdin for e in events if isinstance(e, NodeStartedEvent)}


def test_interactive_exec_gets_the_terminal_when_dop_run_is_attached_to_one(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=True)
    assert calls == [("merge-first", {"interactive": True}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": "terminal", "build/gate": None}


def test_interactive_exec_runs_with_stdin_closed_without_a_terminal(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=False)
    assert calls == [("merge-first", {}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": "closed", "build/gate": None}


def test_a_plain_exec_never_gets_the_terminal(tmp_path: Path) -> None:
    outcome, calls = _run(tmp_path, terminal=True, interactive=False)
    assert calls == [("merge-first", {}), ("pytest", {})]
    assert _stdin_of(outcome) == {"build/ask": None, "build/gate": None}


def test_default_runner_hands_an_interactive_command_its_own_streams(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    saved = os.dup(0)
    os.dup2(read_fd, 0)
    try:
        res = asyncio.run(default_exec_runner('read a && echo "got $a"', tmp_path, {}, interactive=True))
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(read_fd)
    assert res == ExecResult(0)
    assert "got y" in capfd.readouterr().out


def test_default_runner_closes_stdin_of_a_command(tmp_path: Path) -> None:
    res = asyncio.run(default_exec_runner('read a || echo "eof"', tmp_path, {}))
    assert res.returncode == 0
    assert res.stdout == "eof\n"


def test_only_an_exec_module_without_outputs_may_be_interactive() -> None:
    with pytest.raises(ValidationError, match="only an exec module"):
        ModuleSpec.model_validate({"type": "agent", "prompt": "p.md", "interactive": True})
    with pytest.raises(ValidationError, match="declares no outputs"):
        ModuleSpec.model_validate({"type": "exec", "cmd": "x", "interactive": True, "outputs": ["a"]})


def test_log_lines_wait_while_an_interactive_command_has_the_terminal(tmp_path: Path) -> None:
    printed: list[str] = []
    seen_while_asking: list[list[str]] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        if kwargs.get("interactive"):
            # another lane's event while the command waits for an answer
            engine.on_journal_event(NodeStartedEvent(node_id="other/node", flow="other", step_id="node", node_type="exec"))
            seen_while_asking.append(list(printed))
        return ExecResult(0)

    def printer(ev: Any) -> None:
        printed.append(f"{ev.event} {getattr(ev, 'node_id', '')}".strip())

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: True),
        on_journal_event=printer,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error

    # the prompt's own node_started is out before the command starts; nothing follows it until it ends
    assert seen_while_asking[0][-1] == "node_started build/ask"
    held = printed.index("node_started other/node")
    assert printed[held - 1] == "node_started build/ask"
    assert printed[held + 1] == "node_completed build/ask"


def test_without_a_terminal_log_lines_are_not_held_back(tmp_path: Path) -> None:
    printed: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        if cmd == "merge-first":
            engine.on_journal_event(NodeStartedEvent(node_id="other/node", flow="other", step_id="node", node_type="exec"))
            assert printed[-1] == "node_started other/node"
        return ExecResult(0)

    engine = StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
        on_journal_event=lambda ev: printed.append(f"{ev.event} {getattr(ev, 'node_id', '')}".strip()),
    )
    assert asyncio.run(engine.run(only_task="TASK-1")).ok


def test_on_detached_requires_interactive() -> None:
    with pytest.raises(ValidationError, match="on_detached requires interactive: true"):
        ModuleSpec.model_validate({"type": "exec", "cmd": "x", "on_detached": "skip"})


def test_on_detached_skip_journals_warning_and_continues(tmp_path: Path) -> None:
    calls: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append(cmd)
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="skip"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert calls == ["pytest"]

    journal = EventJournal(outcome.events_path.parent)
    events = journal.read_events()
    skipped = [e for e in events if isinstance(e, NodeSkippedEvent)]
    assert len(skipped) == 1
    assert skipped[0].node_id == "build/ask"
    assert "on_detached: skip" in skipped[0].warning

    state = journal.reconstruct()
    assert any(isinstance(w, NodeSkippedEvent) for w in state.warning_events)
    assert state.nodes["TASK-1::build/ask"].status == "completed"
    assert state.nodes["TASK-1::build/ask"].end_kind == "skipped"


def test_on_detached_fail_fails_node_without_running_command(tmp_path: Path) -> None:
    calls: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        calls.append(cmd)
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="fail"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert not outcome.ok
    assert calls == []
    events = EventJournal(outcome.events_path.parent).read_events()
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert len(failed) == 1
    assert failed[0].node_id == "build/ask"
    assert "on_detached: fail" in failed[0].error
    # the failure reaches the node table: node_started comes first, as for every failed node
    state = EventJournal(outcome.events_path.parent).reconstruct()
    assert state.nodes["TASK-1::build/ask"].status == "failed"
    assert "on_detached: fail" in (state.nodes["TASK-1::build/ask"].error or "")


def test_a_skip_warning_outlives_a_later_start_of_the_run(tmp_path: Path) -> None:
    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **kwargs: Any) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        _workflow(interactive=True, on_detached="skip"),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=exec_runner,
        terminal=Terminal(lambda: False),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    journal = EventJournal(outcome.events_path.parent)
    events = journal.read_events()
    started = next(e for e in events if e.event == "run_started")
    journal.append(started.model_copy(update={"ts": started.ts}))  # a resume starts the run again
    state = journal.reconstruct()
    assert any("skipped build/ask" in w for w in state.warnings)
    assert state.node_order[0] == "TASK-1::build/ask"
