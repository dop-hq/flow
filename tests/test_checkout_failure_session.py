"""A node whose disposable checkout cannot be made starts no session, so it keeps the one it has: `dop
resume` continues that session as a retry in the same run does."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from test_engine_and_cli import FakeHarness
from test_module_session import _cut_journal, _sent
from test_prompt_artifacts import _FakeTasks, _task
from test_resume_prompt import FOLLOW, FULL

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    reconstruct_state,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult, Workspace
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

WORKFLOW = {
    "name": "checkout-failure",
    "modules": {
        "review": {
            "type": "agent",
            "access": "read-only",
            "requires": "llm(task:standard)",
            "session": "resume",
            "prompt": FULL,
            "resume_prompt": FOLLOW,
        },
        "gate": {"type": "exec", "cmd": "gate"},
        "fix": {"type": "exec", "cmd": "fix"},
    },
}


class _FullDisk(FakeWorkspaceProvider):
    """Fails the checkout copies numbered in `failing` (1 is the first)."""

    def __init__(self, root: Path, failing: set[int]) -> None:
        super().__init__(root, shared=False, copies=True)
        self.failing = failing
        self.calls = 0
        copy = self.checkout_copy

        def checkout_copy(ws: Workspace, label: str) -> Workspace:
            self.calls += 1
            if self.calls in self.failing:
                raise OSError(28, "No space left on device")
            return copy(ws, label)

        self.checkout_copy = checkout_copy


def _engine(
    tmp_path: Path,
    workspace: FakeWorkspaceProvider,
    requests: list[SessionRequest],
    gates: list[str],
    *,
    park: bool,
) -> StepEngine:
    """`gate` fails once and sends the flow back to `review`. A failing `review` calls `fix` and runs
    again; with `park`, `fix` fails and the unit parks."""
    review = {"use": "review", "on_fail": {"call": "fix", "max": 1, "park": park}}
    steps = [review, {"use": "gate", "on_fail": {"goto": "review", "max": 1}}]
    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "gate":
            gates.append(cmd)
            return ExecResult(1 if len(gates) == 1 else 0)
        return ExecResult(1 if park else 0)

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        requests.append(req)
        return SessionResult(ok=True, session_id=req.resume_session_id or "s-new", text="done")

    tasks = _FakeTasks(_task())
    tasks.capabilities = frozenset()  # type: ignore[attr-defined]  # a park asks whether to comment
    return StepEngine(
        WorkflowSpec.model_validate({**WORKFLOW, "flows": {"build": steps}}),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=workspace,
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=exec_runner,
        read_only="disposable-checkout",
    )


def _checkout_failure(ev: JournalEvent) -> bool:
    return isinstance(ev, NodeFailedEvent) and ev.node_id == "build/review"


def _second_start(ev: JournalEvent) -> bool:
    return isinstance(ev, NodeStartedEvent) and ev.node_id == "build/review" and ev.attempt == 2


@pytest.mark.parametrize(
    "stop",
    [
        pytest.param(_checkout_failure, id="interrupted-after-the-failure"),
        pytest.param(_second_start, id="interrupted-before-the-failure"),
        pytest.param(None, id="parked"),
    ],
)
def test_dop_resume_continues_the_session_after_a_failed_checkout_copy(
    tmp_path: Path, stop: Callable[[JournalEvent], bool] | None
) -> None:
    park = stop is None
    workspace = _FullDisk(tmp_path / "lanes", failing={2})
    requests: list[SessionRequest] = []
    gates: list[str] = []
    outcome = asyncio.run(_engine(tmp_path, workspace, requests, gates, park=park).run(only_task="TASK-41"))
    assert outcome.ok is not park, outcome.error
    if stop is not None:
        assert _sent(requests) == [(None, "FULL"), ("s-new", "FOLLOW")]  # the uninterrupted retry
        _cut_journal(outcome.events_path, stop)
    state = reconstruct_state(EventJournal(outcome.events_path.parent).read_events())
    assert [n.session_id for n in state.nodes.values() if n.node_id == "build/review"] == ["s-new"]

    del requests[:]
    resumed = asyncio.run(
        _engine(tmp_path, workspace, requests, gates, park=park).run(only_task="TASK-41", run_id=outcome.run_id)
    )
    assert resumed.ok, resumed.error
    assert _sent(requests)[0] == ("s-new", "FOLLOW")
