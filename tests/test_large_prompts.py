"""A prompt larger than one argument may be (128 KiB on Linux), and a process that cannot start."""

import asyncio
import errno
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeCompletedEvent, NodeFailedEvent, NodeStartedEvent
from dopflow.plugin import MAX_ARGUMENT_BYTES, default_process_spawner, fits_one_argument
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeRunnerAdapter, FakeWorkspaceProvider

LARGE = 200 * 1024


class Tasks:
    name = "fake"
    capabilities: ClassVar[set[str]] = {"can_comment"}

    def __init__(self, description: str) -> None:
        self.task = Task(id="TASK-1", title="Do it", description=description)
        self.statuses: list[str] = []

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        return [self.task]

    def get_task(self, task_id: str) -> Task:
        return self.task

    def set_status(self, task_id: str, status: Any, note: str | None = None, owner: str | None = None) -> None:
        self.statuses.append(status)

    def add_comment(self, task_id: str, body: str) -> None:
        pass

    def sync(self) -> None:
        pass


def _workflow(first: dict[str, Any], on_fail: bool) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {"first": first, "repair": {"type": "exec", "cmd": "repair"}},
            "flows": {"build": [{"use": "first", **({"on_fail": {"call": "repair", "max": 1}} if on_fail else {})}]},
        }
    )


def _run(
    tmp_path: Path,
    first: dict[str, Any],
    *,
    harness: FakeRunnerAdapter,
    description: str = "",
    exec_error: bool = False,
    on_fail: bool = False,
) -> tuple[Any, list[Any], list[str], Tasks]:
    tasks = Tasks(description)
    commands: list[str] = []

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        commands.append(cmd)
        if exec_error and cmd != "repair":
            raise OSError(errno.E2BIG, "Argument list too long", "/bin/sh")
        return ExecResult(0)

    engine = StepEngine(
        _workflow(first, on_fail),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: harness,
        harness_override="fake",
        exec_runner=exec_runner,
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    return outcome, EventJournal(outcome.events_path.parent).read_events(), commands, tasks


def _ends(events: list[Any]) -> list[str]:
    return [type(e).__name__ for e in events if isinstance(e, NodeStartedEvent | NodeCompletedEvent | NodeFailedEvent)]


def test_one_argument_holds_less_than_128_kib() -> None:
    assert MAX_ARGUMENT_BYTES == 128 * 1024 - 1
    assert fits_one_argument("x" * MAX_ARGUMENT_BYTES)
    assert not fits_one_argument("x" * (MAX_ARGUMENT_BYTES + 1))
    assert not fits_one_argument("é" * (MAX_ARGUMENT_BYTES // 2 + 1))  # bytes count, not characters


def test_spawner_hands_over_a_large_stdin(tmp_path: Path) -> None:
    script = "import sys; print(len(sys.stdin.buffer.read()))"
    proc = asyncio.run(
        default_process_spawner([sys.executable, "-c", script], cwd=tmp_path, env={}, stdin="x" * LARGE)
    )
    assert proc.lines == [str(LARGE)]


def test_spawner_ends_normally_when_the_process_reads_no_stdin(tmp_path: Path) -> None:
    proc = asyncio.run(default_process_spawner(["true"], cwd=tmp_path, env={}, stdin="x" * LARGE))
    assert proc.returncode == 0


@pytest.mark.parametrize("on_fail", [False, True], ids=["failure-transition", "on-fail"])
def test_a_harness_that_cannot_take_the_prompt_fails_the_node_naming_its_size(tmp_path: Path, on_fail: bool) -> None:
    # the fake adapter passes the prompt as an argument to the real spawner, so the start fails
    outcome, events, commands, tasks = _run(
        tmp_path,
        {"type": "agent", "prompt": "Do {{task.description}}"},
        harness=FakeRunnerAdapter("fake", bin="true"),
        description="x" * LARGE,
        on_fail=on_fail,
    )
    assert not outcome.ok
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert failed and f"{LARGE + 3}-byte prompt" in (failed[0].error or "")
    assert "Argument list too long" in (failed[0].error or "")
    assert _ends(events).count("NodeStartedEvent") * 2 == len(_ends(events))
    if on_fail:
        assert commands == ["repair"]
    else:
        assert tasks.statuses[-1] == "blocked"


def test_an_oserror_of_a_harness_ends_the_node(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        raise PermissionError(errno.EACCES, "Permission denied", "claude")

    outcome, events, _, tasks = _run(
        tmp_path, {"type": "agent", "prompt": "Do it"}, harness=FakeRunnerAdapter("fake", handler)
    )
    assert not outcome.ok
    assert _ends(events)[:2] == ["NodeStartedEvent", "NodeFailedEvent"]
    assert "Permission denied" in (outcome.error or "")
    assert tasks.statuses[-1] == "blocked"


def test_an_oserror_at_the_start_of_an_exec_command_ends_the_node(tmp_path: Path) -> None:
    outcome, events, commands, tasks = _run(
        tmp_path, {"type": "exec", "cmd": "check"}, harness=FakeRunnerAdapter("fake"), exec_error=True
    )
    assert not outcome.ok
    assert _ends(events)[:2] == ["NodeStartedEvent", "NodeFailedEvent"]
    failed = next(e for e in events if isinstance(e, NodeFailedEvent))
    assert "5-byte command" in (failed.error or "")
    assert commands == ["check"]
    assert tasks.statuses[-1] == "blocked"
