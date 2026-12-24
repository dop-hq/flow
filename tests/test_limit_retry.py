"""A node whose session ends on an account limit waits for the reset and continues its session."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from test_task_transitions import FakeTasks
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EdgeTakenEvent, EventJournal, NodeFailedEvent, NodeWaitingEvent
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import RESET_MARGIN_SECONDS, PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider

T0 = 1_700_000_000.0


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "limits",
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
                "repair": {"type": "exec", "cmd": "repair"},
            },
            "flows": {"build": [{"use": "impl", "on_fail": {"call": "repair", "max": 1}}]},
        }
    )


def _policy(**options: Any) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {
                "acct-a": {"harness": "claude", "models": {"task": "opus"}},
                "acct-b": {"harness": "claude", "models": {"task": "opus"}},
            },
            "routes": {"task:standard": ["acct-a", "acct-b"]},
            "policy": options,
        }
    )


class Clock:
    def __init__(self) -> None:
        self.now = T0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds + 1.0


def _limited(session_id: str, reset_in: int, tokens: int = 50) -> SessionResult:
    return SessionResult(
        ok=False,
        session_id=session_id,
        end_kind="limit",
        error="usage limit reached",
        tokens=tokens,
        rate=RateWindow(status="rejected", five_hour_resets_at=int(T0) + reset_in),
    )


def _engine(
    tmp_path: Path,
    clock: Clock,
    handler: Any,
    *,
    tasks: FakeTasks | None = None,
    execs: list[str] | None = None,
    **options: Any,
) -> tuple[StepEngine, list[SessionRequest]]:
    reqs: list[SessionRequest] = []

    async def record(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        reqs.append(req)
        return await handler(req, on_event)

    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if execs is not None:
            execs.append(cmd)
        return ExecResult(0)

    switch = options.pop("on_harness_switch", None)
    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy(**options), clock=clock),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, record),
        exec_runner=run_exec,
        sleep_fn=clock.sleep,
        on_harness_switch=switch,
    )
    return engine, reqs


def _events(outcome: Any) -> list[Any]:
    return EventJournal(outcome.events_path.parent).read_events()


def test_limit_waits_for_the_reset_and_continues_its_own_session(tmp_path: Path) -> None:
    clock = Clock()
    execs: list[str] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.resume_session_id is None:
            return _limited("sess-1", reset_in=300)
        return SessionResult(ok=True, session_id="sess-1", text="done", tokens=20)

    engine, reqs = _engine(tmp_path, clock, handler, execs=execs)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    # it continued its own session on the same account, after the reported reset
    assert [r.resume_session_id for r in reqs] == [None, "sess-1"]
    assert [r.prior_tokens for r in reqs] == [0, 50]
    assert clock.slept == [300 + RESET_MARGIN_SECONDS]
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.account, s.attempt, s.switch_mode) for s in starts] == [("acct-a", 1, None), ("acct-a", 1, "continue")]
    # the limit is not a failed attempt: no on_fail edge, no failed node event, no repair
    events = _events(outcome)
    assert not [e for e in events if isinstance(e, EdgeTakenEvent | NodeFailedEvent)]
    assert execs == []
    waits = [e for e in events if isinstance(e, NodeWaitingEvent)]
    assert len(waits) == 1
    assert "account limit on acct-a" in waits[0].reason
    assert waits[0].resets_at == int(T0) + 300
    assert waits[0].tokens == 50
    assert outcome.state.total_tokens == 70


def test_limit_beyond_the_wait_limit_parks_the_run_and_resume_continues_it(tmp_path: Path) -> None:
    clock = Clock()
    tasks = FakeTasks()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.resume_session_id is None:
            return _limited("sess-1", reset_in=3600)
        return SessionResult(ok=True, session_id="sess-1", text="done")

    engine, _ = _engine(
        tmp_path, clock, handler, tasks=tasks, on_harness_switch="park", wait_for_reset_up_to_min=10
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is False
    assert outcome.parked is True
    assert outcome.state.status == "interrupted"
    assert "parked" in (outcome.error or "")
    assert clock.slept == []
    # no failure transition: the task stays in progress
    assert ("status", "blocked", None) not in tasks.writes
    assert tasks.task.status == "in_progress"
    rec = outcome.state.record("build/impl", "TASK-1")
    assert rec is not None and rec.status == "waiting"
    assert rec.resets_at == int(T0) + 3600
    assert not [e for e in _events(outcome) if e.event in {"run_completed", "node_failed"}]

    # dop status shows the waiting node with its reason and reset time
    out = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")], env={"COLUMNS": "300"})
    assert out.exit_code == 0, out.output
    assert "interrupted" in out.output
    assert "waiting: account limit on acct-a" in out.output
    assert "2023-11-14T23:13:20Z" in out.output  # T0 + 3600

    # after the reset, the next run resumes it and continues the same session
    clock.now += 4000
    engine2, reqs2 = _engine(tmp_path, clock, handler, tasks=tasks, wait_for_reset_up_to_min=10)
    outcome2 = asyncio.run(engine2.run(only_task="TASK-1"))
    assert outcome2.ok is True, outcome2.error
    assert outcome2.resumed is True
    assert outcome2.run_id == outcome.run_id
    assert [r.resume_session_id for r in reqs2] == ["sess-1"]


def test_limit_beyond_the_wait_limit_takes_over_on_another_account(tmp_path: Path) -> None:
    clock = Clock()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if not reqs or len(reqs) == 1:
            return _limited("sess-a", reset_in=3600)
        return SessionResult(ok=True, session_id="sess-b", text="done")

    engine, reqs = _engine(tmp_path, clock, handler, wait_for_reset_up_to_min=10)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.account, s.switch_mode) for s in starts] == [("acct-a", None), ("acct-b", "takeover")]
    assert reqs[1].resume_session_id is None
    assert "account limit on acct-a" in reqs[1].prompt
    assert "Previous session log:" in reqs[1].prompt


def _weekly_spent() -> RateWindow:
    """The weekly window is spent for four days; the five-hour one resets within the wait."""
    return RateWindow(
        status="rejected",
        five_hour_util=0.4,
        five_hour_resets_at=int(T0) + 30 * 60,
        seven_day_util=1.0,
        seven_day_resets_at=int(T0) + 4 * 86400,
    )


@pytest.mark.parametrize("reported", ["on the result", "during the session"])
def test_a_spent_weekly_window_hands_over_although_the_five_hour_window_resets_within_the_wait(
    tmp_path: Path, reported: str
) -> None:
    clock = Clock()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if len(reqs) > 1:
            return SessionResult(ok=True, session_id="sess-b", text="done")
        if reported == "during the session":
            assert on_event is not None
            on_event({"type": "rate", "rate": _weekly_spent().model_dump()})
        return SessionResult(
            ok=False,
            session_id="sess-a",
            end_kind="limit",
            error="usage limit reached",
            rate=_weekly_spent() if reported == "on the result" else None,
        )

    engine, reqs = _engine(tmp_path, clock, handler, wait_for_reset_up_to_min=60)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert clock.slept == []
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.account, s.switch_mode) for s in starts] == [("acct-a", None), ("acct-b", "takeover")]
    (wait,) = [e for e in _events(outcome) if isinstance(e, NodeWaitingEvent)]
    assert wait.resets_at == int(T0) + 4 * 86400


def test_a_spent_weekly_window_parks_until_its_own_reset(tmp_path: Path) -> None:
    clock = Clock()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=False, session_id="sess-a", end_kind="limit", rate=_weekly_spent())

    engine, _ = _engine(tmp_path, clock, handler, on_harness_switch="park", wait_for_reset_up_to_min=60)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True, outcome.error
    assert outcome.parked_until == int(T0) + 4 * 86400
    assert clock.slept == []


def test_limit_retries_are_bounded_then_the_node_fails(tmp_path: Path) -> None:
    clock = Clock()
    execs: list[str] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return _limited("sess-1", reset_in=int(clock.now - T0) + 60)

    engine, reqs = _engine(tmp_path, clock, handler, execs=execs, limit_retries=2)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    # 1 session + 2 limit retries per node attempt, then it fails as before: on_fail calls repair,
    # the retried attempt again gets 2 limit retries and the run fails with on_fail exhausted
    assert len(reqs) == 6
    assert execs == ["repair"]
    assert outcome.ok is False
    failed = [e for e in _events(outcome) if isinstance(e, NodeFailedEvent)]
    assert [f.end_kind for f in failed] == ["limit", "limit"]
    assert "policy.limit_retries=2 exhausted" in failed[0].error
    waits = [e for e in _events(outcome) if isinstance(e, NodeWaitingEvent) and "limit retry" in e.reason]
    assert [w.reason.rsplit("(", 1)[1] for w in waits] == ["limit retry 1/2)", "limit retry 2/2)"] * 2


def test_limit_retries_default_and_minimum() -> None:
    assert _policy().policy.limit_retries == 3
    with pytest.raises(ValidationError):
        _policy(limit_retries=0)


def test_node_waiting_event_round_trips_reset_and_usage(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "r")
    j.append(NodeWaitingEvent(node_id="n", reason="x", resets_at=5, tokens=3, cost_usd=0.5))
    ev = j.read_events()[0]
    assert json.loads(ev.model_dump_json())["resets_at"] == 5
    assert isinstance(ev, NodeWaitingEvent) and ev.tokens == 3


class RecordingWorkspace(FakeWorkspaceProvider):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.resets: list[str] = []

    def reset(self, ws: Any, base_ref: str, label: str) -> list[str]:
        self.resets.append(label)
        return []


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_limit_with_no_other_account_free_parks_instead_of_failing(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    tasks = FakeTasks()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return _limited("sess-1", reset_in=3600)

    engine, reqs = _engine(
        tmp_path, clock, handler, tasks=tasks, on_harness_switch=mode, wait_for_reset_up_to_min=10
    )
    workspace = RecordingWorkspace(tmp_path)
    engine.workspace = workspace
    assert engine.router is not None
    engine.router.report_limit("acct-b", resets_at=int(T0) + 3600)  # every account is out of quota

    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.parked is True, outcome.error
    assert outcome.state.status == "interrupted"
    assert len(reqs) == 1
    assert workspace.resets == []  # the lane's work in progress stays
    assert tasks.task.status == "in_progress"
    assert ("status", "blocked", None) not in tasks.writes
    assert not [e for e in _events(outcome) if e.event in {"run_completed", "node_failed"}]


def test_node_started_journals_the_model_and_effort_a_claude_node_runs_with(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="sess-1", text="done", tokens=20)

    engine, reqs = _engine(tmp_path, Clock(), handler)
    assert engine.router is not None
    for account in engine.router.spec.accounts.values():
        account.models["task"] = "claude-opus-5-5-high"
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert [(r.model, r.effort) for r in reqs] == [("claude-opus-5-5", "high")]
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.harness, s.model, s.effort) for s in starts] == [("claude", "claude-opus-5-5", "high")]


def test_node_started_journals_no_effort_for_a_claude_model_without_suffix(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="sess-1", text="done", tokens=20)

    engine, reqs = _engine(tmp_path, Clock(), handler)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert [(r.model, r.effort) for r in reqs] == [("opus", None)]
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.harness, s.model, s.effort) for s in starts] == [("claude", "opus", None)]


def _review_engine(
    tmp_path: Path, clock: Clock, handler: Any, **options: Any
) -> tuple[StepEngine, list[SessionRequest]]:
    engine, reqs = _engine(tmp_path, clock, handler, wait_for_reset_up_to_min=10, **options)
    engine.workflow = WorkflowSpec.model_validate(
        {
            "name": "review",
            "modules": {
                "rev": {
                    "type": "agent",
                    "requires": "llm(task:standard)",
                    "prompt": "review",
                    "outputs": ["review.findings"],
                }
            },
            "flows": {"build": [{"use": "rev"}]},
        }
    )
    return engine, reqs


def _deliver_no_findings(req: SessionRequest) -> None:
    (Path(req.env["DOP_OUTPUT_DIR"]) / "review.findings.json").write_text("[]", encoding="utf-8")


def _first_delivers_then_limit(second_text: str, reset_in: int = 3600) -> Any:
    """The first session delivers an empty findings list and hits the limit; the next one only says `second_text`."""
    calls: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        calls.append(req)
        if len(calls) == 1:
            _deliver_no_findings(req)
            return _limited("sess-a", reset_in=reset_in)
        return SessionResult(ok=True, session_id="sess-b", text=second_text)

    return handler


_HIGH = '```json\n{"review.findings": [{"file": "a.py", "line": 1, "severity": "high", "body": "broken"}]}\n```'


def _severities(outcome: Any) -> list[str]:
    (done,) = [e for e in _events(outcome) if e.event == "node_completed"]
    return [f["severity"] for f in done.outputs["review.findings"]]


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_a_session_on_another_account_must_deliver_its_own_outputs(tmp_path: Path, mode: str) -> None:
    engine, reqs = _review_engine(tmp_path, Clock(), _first_delivers_then_limit("done"), on_harness_switch=mode)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert len(reqs) == 2
    assert outcome.ok is False
    (failed,) = [e for e in _events(outcome) if isinstance(e, NodeFailedEvent)]
    assert "review.findings" in failed.error


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_an_empty_list_of_a_replaced_session_hides_no_high_finding(tmp_path: Path, mode: str) -> None:
    engine, _ = _review_engine(tmp_path, Clock(), _first_delivers_then_limit(_HIGH), on_harness_switch=mode)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert _severities(outcome) == ["high"]


def test_a_session_continued_after_a_limit_keeps_its_outputs(tmp_path: Path) -> None:
    engine, reqs = _review_engine(tmp_path, Clock(), _first_delivers_then_limit("done", reset_in=300))
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert reqs[1].resume_session_id == "sess-a"
    assert _severities(outcome) == []


@pytest.mark.parametrize("mode", ["takeover", "restart", "continue"])
def test_a_resumed_run_keeps_outputs_only_for_the_continued_session(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    handler = _first_delivers_then_limit("done")
    engine, _ = _review_engine(tmp_path, clock, handler, on_harness_switch="park")
    assert asyncio.run(engine.run(only_task="TASK-1")).parked is True

    if mode == "continue":
        clock.now += 4000
    engine2, reqs2 = _review_engine(
        tmp_path, clock, handler, on_harness_switch=None if mode == "continue" else mode
    )
    assert engine2.router is not None
    if mode != "continue":
        engine2.router.report_limit("acct-a", resets_at=int(T0) + 3600)
    outcome = asyncio.run(engine2.run(only_task="TASK-1"))

    assert len(reqs2) == 1
    if mode == "continue":
        assert outcome.ok is True, outcome.error
        assert _severities(outcome) == []
    else:
        assert reqs2[0].resume_session_id is None
        assert outcome.ok is False


def test_a_fresh_session_for_an_unknown_session_id_must_deliver_its_own_outputs(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if len(reqs) == 1:
            _deliver_no_findings(req)
            return _limited("sess-a", reset_in=300)
        if req.resume_session_id is not None:
            return SessionResult(ok=False, end_kind="error", resume_failed=True)
        return SessionResult(ok=True, session_id="sess-b", text="done")

    engine, reqs = _review_engine(tmp_path, Clock(), handler)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert len(reqs) == 3
    assert outcome.ok is False
