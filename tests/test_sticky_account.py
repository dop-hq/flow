"""A resumed node keeps its journaled account: a missing account stops the run at once, while a
quota or cooldown block on a configured account waits or parks as configured."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock
from waits import journaled, until

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import RESET_MARGIN_SECONDS, PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "sticky",
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
            },
            "flows": {"build": [{"use": "impl"}]},
        }
    )


def _policy(accounts: dict[str, dict[str, Any]], *, wait_for_reset_up_to_min: int = 20) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {"task:standard": list(accounts.keys())},
            "policy": {"wait_for_reset_up_to_min": wait_for_reset_up_to_min},
        }
    )


def _seed_interrupted_run(
    runs_dir: Path,
    *,
    run_id: str = "20261211-1000-aaaa",
    task_id: str = "TASK-1",
    account: str = "acct-old",
    harness: str = "claude",
    model: str = "opus",
    session_id: str = "sess-1",
    head: str | None = None,
    prompt_kind: Any = None,
) -> EventJournal:
    journal = EventJournal(runs_dir / run_id)
    journal.append(RunStartedEvent(run_id=run_id, workflow="sticky", entry="build", only_task=task_id))
    journal.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id=task_id,
            attempt=1,
            account=account,
            harness=harness,
            model=model,
            head=head,
            dirty=False if head else None,
            prompt_kind=prompt_kind,
        )
    )
    journal.append(SessionBoundEvent(node_id="build/impl", task_id=task_id, session_id=session_id))
    return journal


def _engine(
    tmp_path: Path,
    clock: Clock,
    router: PolicyRouter,
    *,
    harness_override: str | None = None,
) -> tuple[StepEngine, list[SessionRequest]]:
    requests: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        requests.append(req)
        return SessionResult(ok=True, session_id=req.resume_session_id or "sess-new", text="done")

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=router,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=ok_exec,
        sleep_fn=clock.sleep,
        harness_override=harness_override,
    )
    return engine, requests


@pytest.mark.parametrize("wait_min", [20, 10])
def test_resumed_node_stops_at_once_when_sticky_account_missing_from_policy(
    tmp_path: Path, wait_min: int
) -> None:
    clock = Clock()
    _seed_interrupted_run(tmp_path / "runs", account="acct-old", harness="claude")
    policy = _policy(
        {"acct-new": {"harness": "claude", "models": {"task": "opus"}}},
        wait_for_reset_up_to_min=wait_min,
    )
    engine, requests = _engine(tmp_path, clock, PolicyRouter(policy, clock=clock))

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True
    assert outcome.ok is False
    assert outcome.parked is False
    assert outcome.state.status == "failed"
    assert clock.slept == []
    assert requests == []

    events = EventJournal(outcome.events_path.parent).read_events()
    assert len([e for e in events if isinstance(e, NodeStartedEvent)]) == 1
    assert [e for e in events if isinstance(e, NodeWaitingEvent)] == []
    completed = [e for e in events if isinstance(e, RunCompletedEvent)]
    assert len(completed) == 1
    assert completed[0].ok is False
    reason = completed[0].error or ""
    assert "acct-old" in reason
    assert "restore" in reason.lower() and "policy" in reason.lower()
    assert "--harness <another harness>" in reason


def test_resumed_node_hands_over_with_harness_override_when_sticky_account_missing(tmp_path: Path) -> None:
    clock = Clock()
    _seed_interrupted_run(tmp_path / "runs", account="acct-old", harness="claude")
    policy = _policy({"agy-sub": {"harness": "agy", "models": {"task": "gemini"}}})
    engine, requests = _engine(tmp_path, clock, PolicyRouter(policy, clock=clock), harness_override="agy")

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True
    assert outcome.ok is True, outcome.error
    assert len(requests) == 1
    assert requests[0].resume_session_id is None


def test_resumed_node_with_known_sticky_account_waits_for_quota_block_within_limit(tmp_path: Path) -> None:
    clock = Clock()
    _seed_interrupted_run(tmp_path / "runs", account="acct-a", harness="claude", session_id="sess-1")
    policy = _policy(
        {"acct-a": {"harness": "claude", "models": {"task": "opus"}}},
        wait_for_reset_up_to_min=20,
    )
    router = PolicyRouter(policy, clock=clock)
    router.report_limit("acct-a", resets_at=int(clock.now) + 300)
    engine, requests = _engine(tmp_path, clock, router)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True
    assert outcome.ok is True, outcome.error
    assert clock.slept == [300 + RESET_MARGIN_SECONDS]
    assert len(requests) == 1
    assert requests[0].resume_session_id == "sess-1"
    events = EventJournal(outcome.events_path.parent).read_events()
    waits = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert len(waits) == 1 and "acct-a" in waits[0].reason


def test_resumed_node_with_known_sticky_account_parks_when_quota_block_exceeds_limit(tmp_path: Path) -> None:
    clock = Clock()
    _seed_interrupted_run(tmp_path / "runs", account="acct-a", harness="claude", session_id="sess-1")
    policy = _policy(
        {"acct-a": {"harness": "claude", "models": {"task": "opus"}}},
        wait_for_reset_up_to_min=20,
    )
    router = PolicyRouter(policy, clock=clock)
    router.report_limit("acct-a", resets_at=int(clock.now) + 2400)
    engine, requests = _engine(tmp_path, clock, router)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True
    assert outcome.parked is True
    assert outcome.ok is False
    assert outcome.state.status == "interrupted"
    assert outcome.parked_account == "acct-a"
    assert clock.slept == []
    assert requests == []
    events = EventJournal(outcome.events_path.parent).read_events()
    waits = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert waits and all("acct-a" in w.reason for w in waits)
    assert not [e for e in events if isinstance(e, RunCompletedEvent)]


def _two_account_policy() -> PolicySpec:
    return _policy(
        {
            "acct-a": {"harness": "claude", "models": {"task": "opus"}},
            "acct-b": {"harness": "claude", "models": {"task": "opus"}},
        },
        wait_for_reset_up_to_min=10,
    )


class _RecordingWorkspace(FakeWorkspaceProvider):
    def __init__(self, root: Path) -> None:
        super().__init__(root, commits=True)
        self.resets: list[str] = []

    def reset(self, ws: Any, base_ref: str, label: str) -> list[str]:
        self.resets.append(base_ref)
        return []


def _blocked_sticky_engine(
    tmp_path: Path, clock: Clock, mode: str, *, block_other: bool = False
) -> tuple[StepEngine, list[SessionRequest], _RecordingWorkspace]:
    _seed_interrupted_run(tmp_path / "runs", account="acct-a", harness="claude", session_id="sess-1", head="sha-start")
    router = PolicyRouter(_two_account_policy(), clock=clock)
    router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
    if block_other:
        router.report_limit("acct-b", resets_at=int(clock.now) + 3600)
    engine, requests = _engine(tmp_path, clock, router)
    engine.on_harness_switch = mode  # type: ignore[assignment]
    workspace = _RecordingWorkspace(tmp_path)
    engine.workspace = workspace
    return engine, requests, workspace


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_sticky_account_blocked_beyond_the_limit_starts_on_another_account(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    engine, requests, workspace = _blocked_sticky_engine(tmp_path, clock, mode)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert len(requests) == 1 and requests[0].resume_session_id is None
    assert ("account limit on acct-a" in requests[0].prompt) == (mode == "takeover")
    starts = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    assert [(s.account, s.switch_mode, s.takeover_from) for s in starts] == [
        ("acct-a", None, None),
        ("acct-b", mode, "claude"),
    ]
    # a restart goes back to the commit the node started on
    assert workspace.resets == (["sha-start"] if mode == "restart" else [])


def test_sticky_account_blocked_beyond_the_limit_parks_with_park_mode(tmp_path: Path) -> None:
    engine, requests, workspace = _blocked_sticky_engine(tmp_path, Clock(), "park")

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True and outcome.parked_account == "acct-a"
    assert requests == [] and workspace.resets == []


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_sticky_account_blocked_beyond_the_limit_parks_when_no_other_account_is_free(
    tmp_path: Path, mode: str
) -> None:
    engine, requests, workspace = _blocked_sticky_engine(tmp_path, Clock(), mode, block_other=True)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True and outcome.parked_account == "acct-a"
    assert requests == [] and workspace.resets == []


def test_sticky_account_blocked_beyond_the_limit_takes_over_once_another_account_frees_within_the_wait(
    tmp_path: Path,
) -> None:
    clock = Clock()
    engine, requests, _ = _blocked_sticky_engine(tmp_path, clock, "takeover")
    assert engine.router is not None
    engine.router.report_limit("acct-b", resets_at=int(clock.now) + 300)  # frees within the wait

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert len(requests) == 1 and requests[0].resume_session_id is None
    starts = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    assert [(s.account, s.switch_mode) for s in starts] == [("acct-a", None), ("acct-b", "takeover")]


def test_session_resume_edge_takes_over_when_the_sticky_account_is_blocked_beyond_the_limit(
    tmp_path: Path,
) -> None:
    clock = Clock()
    wf = WorkflowSpec.model_validate(
        {
            "name": "sticky",
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "implement"},
                "rev": {
                    "type": "agent",
                    "requires": "llm(review)",
                    "prompt": "review",
                    "outputs": ["review.findings"],
                },
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "rev", "on_findings": {"goto": "impl", "session": "resume", "max": 2}},
                ]
            },
        }
    )
    accounts = {
        "acct-a": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
        "acct-b": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
    }
    policy = PolicySpec.model_validate(
        {
            "accounts": accounts,
            "routes": {"task:standard": ["acct-a", "acct-b"], "review": ["acct-b"]},
            "policy": {"wait_for_reset_up_to_min": 10},
        }
    )
    router = PolicyRouter(policy, clock=clock)
    requests: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        requests.append(req)
        if req.prompt == "review":
            # the implement session's account hit its limit meanwhile
            router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
            body = '[{"severity": "high", "body": "fix"}]' if len(requests) == 2 else "[]"
            return SessionResult(ok=True, session_id="rev", text=f'```json\n{{"review.findings": {body}}}\n```')
        return SessionResult(ok=True, session_id=f"impl-{len(requests)}", text="done")

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=ok_exec,
        sleep_fn=clock.sleep,
    )
    engine.on_harness_switch = "takeover"

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    starts = [
        e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)
    ]
    impl = [s for s in starts if s.step_id == "impl"]
    assert [(s.account, s.switch_mode, s.takeover_from) for s in impl] == [
        ("acct-a", None, None),
        ("acct-b", "takeover", "claude"),
    ]
    assert [r.resume_session_id for r in requests if r.prompt != "review"] == [None, None]


def _full_account_with_park_switch(
    tmp_path: Path, clock: Clock
) -> tuple[StepEngine, list[SessionRequest], PolicyRouter]:
    """An interrupted node on acct-a, whose one slot another lane holds, resumed with another
    harness and `park`."""
    _seed_interrupted_run(tmp_path / "runs", account="acct-a", harness="claude", session_id="sess-1")
    policy = _policy(
        {
            "acct-a": {"harness": "claude", "models": {"task": "opus"}, "max_concurrent": 1},
            "agy-sub": {"harness": "agy", "models": {"task": "gemini"}},
        },
        wait_for_reset_up_to_min=10,
    )
    router = PolicyRouter(policy, clock=clock)
    assert router.try_reserve("acct-a")  # the other lane
    engine, requests = _engine(tmp_path, clock, router, harness_override="agy")
    engine.on_harness_switch = "park"
    return engine, requests, router


def _active(router: PolicyRouter, name: str) -> int:
    return next(a.active for a in router.account_statuses() if a.name == name)


def test_park_switch_waits_for_the_blocked_account_and_holds_one_of_its_slots(tmp_path: Path) -> None:
    clock = Clock()
    engine, requests, router = _full_account_with_park_switch(tmp_path, clock)
    router.report_limit("acct-a", resets_at=int(clock.now) + 300)
    during: list[tuple[int, bool]] = []
    harness_factory = engine.harness_factory

    def factory(name: str) -> Any:
        during.append((_active(router, "acct-a"), router.try_reserve("acct-a")))
        return harness_factory(name)

    engine.harness_factory = factory

    async def scenario() -> Any:
        run = asyncio.ensure_future(engine.run(only_task="TASK-1"))
        queued = "parked on acct-a: max_concurrent reached"
        await until(lambda: journaled(engine.runs_dir, NodeWaitingEvent, reason=queued), "the node to queue")
        # past the reset, the node queues for the slot the other lane holds
        assert requests == [] and not run.done()
        router.release("acct-a")  # the other lane ends
        return await run

    outcome = asyncio.run(scenario())

    assert outcome.ok is True, outcome.error
    assert clock.slept == [300 + RESET_MARGIN_SECONDS]
    assert [r.resume_session_id for r in requests] == ["sess-1"]
    # max_concurrent holds while the node runs and afterwards
    assert during == [(1, False)]
    assert _active(router, "acct-a") == 0
    starts = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    assert [(s.account, s.switch_mode) for s in starts] == [("acct-a", None), ("acct-a", "park")]


def test_park_switch_parks_on_a_long_block_and_leaves_the_other_lanes_slot(tmp_path: Path) -> None:
    clock = Clock()
    engine, requests, router = _full_account_with_park_switch(tmp_path, clock)
    router.report_limit("acct-a", resets_at=int(clock.now) + 7200)

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True and outcome.parked_account == "acct-a", outcome.error
    assert requests == []
    assert _active(router, "acct-a") == 1


def test_park_switch_continues_the_session_with_the_follow_up_it_was_sent(tmp_path: Path) -> None:
    _seed_interrupted_run(tmp_path / "runs", account="acct-a", prompt_kind="resume")
    policy = _policy(
        {
            "acct-a": {"harness": "claude", "models": {"task": "opus"}},
            "agy-sub": {"harness": "agy", "models": {"task": "gemini"}},
        }
    )
    clock = Clock()
    engine, requests = _engine(tmp_path, clock, PolicyRouter(policy, clock=clock), harness_override="agy")
    engine.on_harness_switch = "park"
    engine.workflow.modules["impl"].resume_prompt = "follow up"

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert [(r.prompt, r.resume_session_id) for r in requests] == [("follow up", "sess-1")]
