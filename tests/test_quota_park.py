"""A node whose account wait exceeds `policy.wait_for_reset_up_to_min` parks its run: the run ends
interrupted, and `dop resume` or the next `dop run` continues it at the waiting node."""

import asyncio
import io
from pathlib import Path
from typing import Any

from rich.console import Console
from test_engine_and_cli import FakeHarness
from test_limit_retry import T0, Clock
from test_scheduler import _tasks
from test_task_transitions import FakeTasks

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeWaitingEvent
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.scheduler import Scheduler, read_state, render_status
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

RESET_IN = 2858


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "quota-park",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {
                "impl": {
                    "type": "agent",
                    "requires": "llm(task:standard)",
                    "prompt": "implement {{task.id}}",
                },
                "review": {
                    "type": "agent",
                    "requires": "llm(review)",
                    "prompt": "review {{task.id}}",
                },
            },
            "flows": {"build": [{"use": "impl"}, {"use": "review"}]},
        }
    )


def _policy(wait_min: int = 20) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {
                "acct-impl": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
                "claude-sub": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
            },
            "routes": {"task:standard": ["acct-impl"], "review": ["claude-sub"]},
            "policy": {"wait_for_reset_up_to_min": wait_min},
        }
    )


class Sessions:
    """Fake sessions: the implement session uses up claude-sub's quota, the review waits for it."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.router: PolicyRouter | None = None
        self.prompts: list[str] = []

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        self.prompts.append(req.prompt)
        if req.prompt.startswith("implement") and self.router is not None:
            self.router.report_limit("claude-sub", resets_at=int(self.clock.now) + RESET_IN)
        return SessionResult(ok=True, session_id=f"s-{len(self.prompts)}", text="done")


async def _ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
    return ExecResult(0)


def _engine(tmp_path: Path, clock: Clock, sessions: Sessions, tasks: Any, wait_min: int = 20) -> StepEngine:
    router = PolicyRouter(_policy(wait_min), clock=clock)
    sessions.router = router
    return StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, sessions),
        exec_runner=_ok_exec,
        sleep_fn=clock.sleep,
    )


def test_wait_beyond_the_limit_parks_the_run_and_resume_continues_at_the_waiting_node(
    tmp_path: Path,
) -> None:
    clock = Clock()
    tasks = FakeTasks()
    sessions = Sessions(clock)

    outcome = asyncio.run(_engine(tmp_path, clock, sessions, tasks).run(only_task="TASK-1"))

    # the run ends interrupted, not failed, and writes no board transition
    assert outcome.parked is True, outcome.error
    assert outcome.state.status == "interrupted"
    assert outcome.parked_account == "claude-sub"
    assert outcome.parked_until is not None and outcome.parked_until >= int(T0) + RESET_IN
    assert clock.slept == []
    assert ("status", "blocked", None) not in tasks.writes
    assert tasks.task.status == "in_progress"
    events = EventJournal(outcome.events_path.parent).read_events()
    assert not [e for e in events if e.event in {"run_completed", "node_failed"}]
    assert [e.task_event for e in events if e.event == "board_transition"] == ["start"]
    # the journal names the account, the wait and the limit
    waits = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert len(waits) == 1 and waits[0].node_id == "build/review"
    assert "claude-sub" in waits[0].reason
    assert f"wait {waits[0].wait_seconds}s > limit 1200s" in waits[0].reason
    assert waits[0].wait_seconds is not None and waits[0].wait_seconds > 1200
    assert waits[0].resets_at == outcome.parked_until

    # after the reset, resume continues at the review node: implement does not run again
    clock.now = float(outcome.parked_until) + 1
    sessions.prompts.clear()
    outcome2 = asyncio.run(_engine(tmp_path, clock, sessions, tasks).run(only_task="TASK-1"))
    assert outcome2.ok is True, outcome2.error
    assert outcome2.resumed is True and outcome2.run_id == outcome.run_id
    assert sessions.prompts == ["review TASK-1"]


def test_a_parked_run_stops_only_its_own_lane(tmp_path: Path) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    sessions = Sessions(clock)

    outcome = asyncio.run(Scheduler(_engine(tmp_path, clock, sessions, tasks), tasks=tasks, sleep_fn=clock.sleep).run())

    # T-1 parks on claude-sub; acct-impl is not blocked, so the scheduler starts T-2, which parks too
    assert [(u.unit_id, u.parked) for u in outcome.units] == [("T-1", True), ("T-2", True)]
    assert sessions.prompts == ["implement T-1", "implement T-2"]
    # the stop reason names every parked run with its account and when it frees up
    assert outcome.stop_reason.count("account claude-sub frees up at 2023-11-14T23:") == 2
    assert "run " in outcome.stop_reason and "T-1" in outcome.stop_reason and "T-2" in outcome.stop_reason
    state = read_state(tmp_path / "runs")
    assert state is not None and state["units"]["T-1"]["parked_account"] == "claude-sub"
    assert state["units"]["T-1"]["parked_until"] >= int(T0) + RESET_IN
    assert tasks.get_task("T-2").status == "in_progress"
    # `dop status` lists every parked run with its account and when it frees up
    console = Console(width=200, record=True, file=io.StringIO())
    console.print(render_status(tmp_path / "runs", state))
    lines = [ln for ln in console.export_text().splitlines() if ln.startswith("parked on quota:")]
    assert len(lines) == 2
    for unit, line in zip(("T-1", "T-2"), lines, strict=True):
        assert f"unit {unit}" in line and "account claude-sub frees up at 2023-11-14T23:" in line

    # the next `dop run` after the reset resumes the parked runs before it picks anything else
    clock.now += RESET_IN + 600
    sessions.prompts.clear()
    rest = asyncio.run(Scheduler(_engine(tmp_path, clock, sessions, tasks), tasks=tasks, sleep_fn=clock.sleep).run())
    assert [(u.unit_id, u.resumed, u.ok) for u in rest.units] == [
        ("T-1", True, True),
        ("T-2", True, True),
    ]


def test_an_account_no_route_names_does_not_keep_the_scheduler_going(tmp_path: Path) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "routed": {"harness": "claude", "models": {"task": "opus"}},
                "spare": {"harness": "claude", "models": {"task": "opus"}},
            },
            "routes": {"task:standard": ["routed"], "review": ["routed"]},
            "policy": {"wait_for_reset_up_to_min": 20},
        }
    )
    router = PolicyRouter(policy, clock=clock)
    router.report_limit("routed", resets_at=int(clock.now) + RESET_IN)
    sessions = Sessions(clock)
    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, sessions),
        exec_runner=_ok_exec,
        sleep_fn=clock.sleep,
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks, sleep_fn=clock.sleep).run())
    assert outcome.units == [] and "out of quota" in outcome.stop_reason
    assert tasks.get_task("T-1").status == "ready"


def test_a_kind_without_a_route_may_use_every_account(tmp_path: Path) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "blocked": {"harness": "claude", "models": {"task": "opus"}},
                "free": {"harness": "claude", "models": {"task": "opus"}},
            },
            "routes": {"bulk": ["blocked"]},  # a route this workflow never uses
            "policy": {"wait_for_reset_up_to_min": 20},
        }
    )
    router = PolicyRouter(policy, clock=clock)
    router.report_limit("blocked", resets_at=int(clock.now) + RESET_IN)
    sessions = Sessions(clock)
    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, sessions),
        exec_runner=_ok_exec,
        sleep_fn=clock.sleep,
    )
    outcome = asyncio.run(Scheduler(engine, tasks=tasks, sleep_fn=clock.sleep).run())
    # neither kind has a route, so "free" is usable and the scheduler starts T-1
    assert [u.unit_id for u in outcome.units] == ["T-1"] and outcome.units[0].ok
    assert "out of quota" not in outcome.stop_reason


def test_a_limit_of_zero_minutes_parks_at_any_wait(tmp_path: Path) -> None:
    clock = Clock()
    tasks = FakeTasks()
    sessions = Sessions(clock)

    outcome = asyncio.run(_engine(tmp_path, clock, sessions, tasks, wait_min=0).run(only_task="TASK-1"))

    # 0 minutes means no wait: the run parks at once, it does not wait for the reset
    assert outcome.parked is True, outcome.error
    assert outcome.state.status == "interrupted"
    assert clock.slept == []
    events = EventJournal(outcome.events_path.parent).read_events()
    (wait,) = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert "> limit 0s" in wait.reason


def test_a_limit_of_zero_minutes_stops_the_scheduler_instead_of_waiting_for_a_reset(tmp_path: Path) -> None:
    clock = Clock()
    engine = _engine(tmp_path, clock, Sessions(clock), FakeTasks(), wait_min=0)
    assert engine.router is not None
    for name in engine.router.spec.accounts:
        engine.router.report_limit(name, resets_at=int(clock.now) + 60)
    scheduler = Scheduler(engine, tasks=engine.tasks, sleep_fn=clock.sleep)

    outcome = asyncio.run(scheduler.run())

    assert outcome.units == [] and "out of quota" in outcome.stop_reason
    assert clock.slept == []


def test_an_experiment_on_a_bare_kind_keeps_its_arm_accounts_usable_for_a_tiered_request(tmp_path: Path) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    policy = PolicySpec.model_validate(
        {
            "accounts": {
                "a": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
                "b": {"harness": "claude", "models": {"task": "opus", "review": "opus"}},
            },
            "routes": {"task:standard": ["a"], "review": ["a"]},
            "experiments": {
                "ab": {"applies_to": "review", "arms": {"control": {"account": "a"}, "variant": {"account": "b"}}}
            },
        }
    )
    workflow = _wf()
    workflow.modules["review"].requires = "llm(review:standard)"
    engine = StepEngine(
        workflow,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(policy, clock=clock),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, Sessions(clock)),
        exec_runner=_ok_exec,
        sleep_fn=clock.sleep,
    )
    assert "b" in Scheduler(engine, tasks=tasks, sleep_fn=clock.sleep)._usable_accounts()
