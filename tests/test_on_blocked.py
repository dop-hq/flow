"""A module with `on_blocked: fail` fails when a quota blocks its accounts, and the step's `on_fail`
edge goes on without it, where the default waits and may park the run."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from test_limit_retry import T0, Clock, _limited
from test_task_transitions import FakeTasks
from waits import until

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, LockHolder, NodeFailedEvent, NodeStartedEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

LONG = 90_000


def _wf(on_blocked: str = "fail") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "on-blocked",
            "tasks": {"provider": "yaml"},
            "modules": {
                "second-review": {
                    "type": "agent",
                    "requires": "llm(second:high)",
                    "prompt": "second {{task.id}}",
                    "on_blocked": on_blocked,
                },
                "note-missing": {"type": "exec", "cmd": "note {{failure.node}} {{failure.error}}"},
                "review": {"type": "agent", "requires": "llm(review)", "prompt": "review {{task.id}}"},
            },
            "flows": {
                "build": [
                    {"use": "second-review", "on_fail": {"call": "note-missing", "then": "review", "max": 1}},
                    {"use": "review"},
                ]
            },
        }
    )


def _engine(tmp_path: Path, clock: Clock, *, on_blocked: str = "fail", limited: bool = False, blocked: bool = True) -> Any:
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "scarce": {"harness": "claude", "models": {"second": {"high": "sonnet"}}},
                "main": {"harness": "claude", "models": {"review": "opus"}},
            },
            "routes": {"second": ["scarce"], "review": ["main"]},
        }
    )
    router = PolicyRouter(policy, clock=clock)
    if blocked:
        router.report_limit("scarce", resets_at=int(T0) + LONG)
    prompts: list[str] = []
    commands: list[str] = []

    async def session(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        prompts.append(req.prompt)
        if limited and req.prompt.startswith("second"):
            return _limited("s-limit", LONG)
        return SessionResult(ok=True, session_id=f"s-{len(prompts)}", text="done")

    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        commands.append(cmd)
        return ExecResult(0)

    engine = StepEngine(
        _wf(on_blocked),
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=FakeTasks(),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, session),
        exec_runner=run_exec,
        sleep_fn=clock.sleep,
    )
    return engine, prompts, commands


def test_a_blocked_account_fails_the_node_and_the_flow_goes_on_without_it(tmp_path: Path) -> None:
    clock = Clock()
    engine, prompts, commands = _engine(tmp_path, clock)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert clock.slept == []
    assert prompts == ["review TASK-1"]
    assert len(commands) == 1 and "build/second-review" in commands[0] and "scarce" in commands[0]
    events = EventJournal(outcome.events_path.parent).read_events()
    # the journal names the account and the model that did not run
    started = next(e for e in events if isinstance(e, NodeStartedEvent))
    assert (started.node_id, started.account, started.model) == ("build/second-review", "scarce", "sonnet")
    failed = [e for e in events if isinstance(e, NodeFailedEvent)]
    assert [(e.node_id, e.end_kind) for e in failed] == [("build/second-review", "limit")]
    assert not [e for e in events if e.event == "node_waiting"]


def test_a_session_that_ends_on_the_limit_fails_the_node_without_a_retry(tmp_path: Path) -> None:
    clock = Clock()
    engine, prompts, commands = _engine(tmp_path, clock, blocked=False, limited=True)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert clock.slept == []
    assert prompts == ["second TASK-1", "review TASK-1"]
    assert len(commands) == 1 and "usage limit reached" in commands[0]


def test_an_interrupted_node_whose_account_is_blocked_on_resume_fails(tmp_path: Path) -> None:
    clock = Clock()
    engine, prompts, _ = _engine(tmp_path, clock, blocked=False)

    async def stopped(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        raise asyncio.CancelledError

    engine.harness_factory = lambda name: FakeHarness(name, stopped)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(engine.run(only_task="TASK-1"))

    again, prompts, commands = _engine(tmp_path, clock)
    outcome = asyncio.run(again.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert outcome.resumed is True
    assert prompts == ["review TASK-1"]
    assert len(commands) == 1 and "scarce" in commands[0]


def test_an_account_at_max_concurrent_is_still_waited_for(tmp_path: Path) -> None:
    engine, prompts, commands = _engine(tmp_path, Clock(), blocked=False)
    router = engine.router
    router.spec.accounts["scarce"].max_concurrent = 1
    other = LockHolder(run_id="other", task_id="TASK-9", node_id="build/second-review")
    assert router.try_reserve("scarce", holder=other)

    async def run() -> Any:
        running = asyncio.create_task(engine.run(only_task="TASK-1"))
        await until(lambda: any("node_waiting" in f.read_text() for f in tmp_path.rglob("events.jsonl")), "the wait")
        assert prompts == []
        router.release("scarce", holder=other)
        return await running

    outcome = asyncio.run(run())

    assert outcome.ok is True, outcome.error
    assert (prompts, commands) == (["second TASK-1", "review TASK-1"], [])


def test_the_default_parks_the_run_on_the_same_block(tmp_path: Path) -> None:
    engine, prompts, commands = _engine(tmp_path, Clock(), on_blocked="wait")

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True
    assert (prompts, commands) == ([], [])


def test_only_an_agent_module_takes_on_blocked() -> None:
    with pytest.raises(ValidationError, match="only an agent module may set on_blocked"):
        WorkflowSpec.model_validate(
            {
                "name": "w",
                "tasks": {"provider": "yaml"},
                "modules": {"x": {"type": "exec", "cmd": "true", "on_blocked": "fail"}},
                "flows": {"build": [{"use": "x"}]},
            }
        )
