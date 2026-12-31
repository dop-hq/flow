"""A unit run of a wave that parks on an account limit: its pool waits for the account's reset and
continues the unit run with its sessions while units on other accounts go on, or, when the reset
lies beyond `policy.wait_for_reset_up_to_min`, starts no further unit and parks the wave run."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_limit_retry import T0

pytestmark = pytest.mark.usefixtures("pool_order")
from test_wave import Execs, FakeHarness, _data, _events, _tasks, _unit_runs, _wave
from test_wave import _engine as _wave_engine
from test_wave_lane_gone import VanishingLanes
from waits import journaled, until

from dopflow.engine import StepEngine, interrupted_waves
from dopflow.journal import (
    KeptLaneGoneEvent,
    PoolEndedEvent,
    RunCompletedEvent,
    StartDroppedEvent,
    UnitRunEndedEvent,
    UnitRunParkedEvent,
    UnitRunStartedEvent,
    kept_lane_tasks,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider


class Clock:
    """The router's clock; a sleep moves it on once `wake`, when set, is true."""

    def __init__(self) -> None:
        self.now = T0
        self.slept: list[float] = []
        self.wake: Callable[[], object] | None = None

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if self.wake is not None:
            await until(self.wake, "what the sleep waits for")
        self.now += seconds + 1.0


class QuotaHarness:
    """Fake sessions: the first session of a task in `limited` ends on acct-a's limit, which resets
    `reset_in` seconds later; a session of a task in `slow` ends once a unit run parked and takes
    `slow_s` seconds of the clock."""

    name = "claude"
    supports_subagents = False

    def __init__(self, clock: Clock, *, limited: str, reset_in: int, slow: str | None = None, slow_s: int = 0) -> None:
        self.clock = clock
        self.limited = limited
        self.reset_in = reset_in
        self.slow = slow
        self.slow_s = slow_s
        self.calls: list[SessionRequest] = []
        self.runs_dir: Path | None = None

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        task = req.env["DOP_TASK_ID"]
        first = task not in [r.env["DOP_TASK_ID"] for r in self.calls]
        self.calls.append(req)
        if task == self.limited and first:
            return SessionResult(
                ok=False,
                session_id=f"s-{task}",
                end_kind="limit",
                error="usage limit reached",
                rate=RateWindow(status="rejected", five_hour_resets_at=int(self.clock.now) + self.reset_in),
            )
        if task == self.slow:
            runs = self.runs_dir
            assert runs is not None
            await until(lambda: journaled(runs, UnitRunParkedEvent), "a parked unit run")
            self.clock.now += self.slow_s
        return SessionResult(ok=True, session_id=f"s-{task}", text="done")

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return None

    def sessions(self) -> list[tuple[str, str | None]]:
        return [(r.env["DOP_TASK_ID"], r.resume_session_id) for r in self.calls]


def _policy(wait_min: int = 20) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {
                "acct-a": {"harness": "claude", "models": {"task": {"a": "opus"}}},
                "acct-b": {"harness": "claude", "models": {"task": {"b": "opus"}}},
            },
            "routes": {"task:a": ["acct-a"], "task:b": ["acct-b"]},
            "policy": {"wait_for_reset_up_to_min": wait_min},
        }
    )


def _workflow() -> WorkflowSpec:
    """The wave workflow whose implement node asks for its task's tier, so tier `a` and `b` tasks
    route to their own account."""
    data = _data()
    data["modules"]["impl"]["requires"] = "llm(task:{{task.tier}})"
    return WorkflowSpec.model_validate(data)


def _engine(
    tmp_path: Path,
    tasks: FakeTaskProvider,
    harness: QuotaHarness,
    clock: Clock,
    execs: Any,
    wait_min: int = 20,
) -> StepEngine:
    harness.runs_dir = tmp_path / "runs"
    return StepEngine(
        _workflow(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy(wait_min), clock=clock),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: harness,
        exec_runner=execs,
        sleep_fn=clock.sleep,
        on_harness_switch="park",
    )


def test_a_parked_unit_run_continues_with_its_session_after_the_reset_while_units_on_other_accounts_go_on(
    tmp_path: Path,
) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "tier": "a"}, {"id": "T-2", "tier": "b"}, {"id": "T-3", "tier": "b"})
    # T-1 parks on acct-a, whose reset lies 30 min away; T-2 on acct-b takes 15 min, so the reset
    # comes within the 20 min wait once T-2 ends
    harness = QuotaHarness(clock, limited="T-1", reset_in=30 * 60, slow="T-2", slow_s=15 * 60)
    clock.wake = lambda: journaled(tmp_path / "runs", UnitRunEndedEvent, unit="T-3")
    outcome = _wave(_engine(tmp_path, tasks, harness, clock, Execs()))

    assert outcome.ok and outcome.landed, outcome.error
    events = _events(outcome.events_path)
    parks = [(e.unit, e.waits, e.account) for e in events if isinstance(e, UnitRunParkedEvent)]
    # the pool holds T-1 while its reset lies beyond the wait, then waits for it once T-2 ended
    assert parks == [("T-1", False, "acct-a"), ("T-1", True, "acct-a")]
    waiting = next(e for e in events if isinstance(e, UnitRunParkedEvent) and e.waits)
    assert waiting.wait_seconds is not None and 0 < waiting.wait_seconds <= 20 * 60
    # T-3 on acct-b starts while the pool waits for acct-a, before T-1 continues
    assert harness.sessions() == [("T-1", None), ("T-2", None), ("T-3", None), ("T-1", "s-T-1")]
    # T-1 continues the same unit run, with the session it started (P6)
    starts = [(e.unit, e.run_id) for e in events if isinstance(e, UnitRunStartedEvent)]
    t1_runs = {run_id for unit, run_id in starts if unit == "T-1"}
    assert [u for u, _ in starts].count("T-1") == 2 and len(t1_runs) == 1
    runs = _unit_runs(outcome)
    assert runs["T-1"].run_id in t1_runs
    assert runs["T-1"].reconstruct().status == "completed"
    ended = {e.unit: (e.status, e.landed) for e in events if isinstance(e, UnitRunEndedEvent)}
    assert ended == {"T-1": ("ok", True), "T-2": ("ok", True), "T-3": ("ok", True)}
    pool_end = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert sorted(pool_end.landed) == ["T-1", "T-2", "T-3"] and pool_end.not_landed == []
    assert all(tasks.get_task(t).status == "done" for t in ("T-1", "T-2", "T-3"))


def test_a_reset_beyond_the_wait_starts_no_further_unit_lets_the_running_ones_end_and_parks_the_wave(
    tmp_path: Path,
) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "tier": "a"}, {"id": "T-2", "tier": "b"}, {"id": "T-3", "tier": "b"})
    harness = QuotaHarness(clock, limited="T-1", reset_in=2 * 3600, slow="T-2", slow_s=60)
    execs = Execs()
    outcome = _wave(_engine(tmp_path, tasks, harness, clock, execs))

    # the wave run parks: interrupted, no transition, its unit runs keep their sessions
    assert outcome.parked and not outcome.ok and not outcome.landed
    assert outcome.parked_account == "acct-a"
    assert outcome.parked_until is not None and outcome.parked_until >= int(T0) + 2 * 3600
    assert "acct-a" in (outcome.error or "") and "wait_for_reset_up_to_min" in (outcome.error or "")
    assert outcome.state.status == "interrupted"
    events = _events(outcome.events_path)
    assert not [e for e in events if isinstance(e, RunCompletedEvent | PoolEndedEvent)]
    assert [(e.unit, e.waits) for e in events if isinstance(e, UnitRunParkedEvent)] == [("T-1", False)]
    # T-2, running when T-1 parked, ends and lands on the wave lane; T-3 never starts
    assert harness.sessions() == [("T-1", None), ("T-2", None)]
    assert {e.unit for e in events if isinstance(e, UnitRunStartedEvent)} == {"T-1", "T-2"}
    assert [(e.unit, e.status, e.landed) for e in events if isinstance(e, UnitRunEndedEvent)] == [("T-2", "ok", True)]
    assert [(u.unit_id, u.status) for u in outcome.units] == [("T-2", "ok"), ("T-1", "interrupted")]
    assert not [c for c in execs.cmds() if c.startswith("finish")]
    # T-1's unit run is interrupted at its node, the board keeps it in progress
    assert _unit_runs(outcome)["T-1"].reconstruct().status == "interrupted"
    assert tasks.get_task("T-1").status == "in_progress"
    assert tasks.get_task("T-3").status == "ready"
    assert [j.run_id for j in interrupted_waves(tmp_path / "runs")] == [outcome.run_id]


@pytest.mark.order_free
def test_a_wait_of_zero_minutes_holds_a_parked_unit_run_instead_of_waiting_for_its_reset(tmp_path: Path) -> None:
    clock = Clock()
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1", "tier": "a"})
    harness = QuotaHarness(clock, limited="T-1", reset_in=4 * 86400)
    outcome = _wave(_engine(tmp_path, tasks, harness, clock, Execs(), wait_min=0))

    assert outcome.parked and outcome.parked_account == "acct-a", outcome.error
    assert clock.slept == []
    assert harness.sessions() == [("T-1", None)]
    events = _events(outcome.events_path)
    assert [(e.unit, e.waits) for e in events if isinstance(e, UnitRunParkedEvent)] == [("T-1", False)]


@pytest.mark.parametrize("slow_s", [15 * 60, 35 * 60], ids=["the pool waits", "the reset has passed"])
def test_a_lane_removed_while_its_unit_run_is_held_is_seen_before_it_continues(tmp_path: Path, slow_s: int) -> None:
    data = _data()
    data["units"] = {"by": "parent"}
    data["modules"]["impl"]["requires"] = "llm(task:{{task.tier}})"
    wf = WorkflowSpec.model_validate(data)
    tasks = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1", "parent_id": "P", "tier": "a"},
        {"id": "T-2", "parent_id": "P", "tier": "a"},
        {"id": "S-1", "tier": "b", "status": "todo"},
    )
    lanes = VanishingLanes(tmp_path / "lanes")
    router = PolicyRouter(_policy())
    first = _wave(_wave_engine(wf, tmp_path, tasks, FakeHarness(fail={"T-2"}), Execs(), router=router, workspace=lanes))
    assert kept_lane_tasks(tmp_path / "runs") == {"P": ["T-1"]}, first.error

    tasks.set_status("T-2", "ready")
    tasks.set_status("S-1", "ready")
    clock = Clock()
    # the reset lies 30 min away, so the pool holds P; once S-1 ends, it waits for what is left of it
    reset_in = 30 * 60
    harness = QuotaHarness(clock, limited="T-2", reset_in=reset_in, slow="S-1", slow_s=slow_s)
    harness.runs_dir = tmp_path / "runs"
    # the lane goes during the wait, or, with no wait left, once S-1 ended
    lanes.gone = (
        (lambda: clock.slept)
        if slow_s < reset_in
        else (lambda: journaled(tmp_path / "runs", UnitRunEndedEvent, unit="S-1"))
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(_policy(), clock=clock),
        tasks=tasks,
        workspace=lanes,
        harness_factory=lambda name: harness,
        exec_runner=Execs(),
        sleep_fn=clock.sleep,
        on_harness_switch="park",
    )
    outcome = _wave(engine)

    assert outcome.ok and outcome.landed, outcome.error
    assert bool(clock.slept) == (slow_s < reset_in)
    assert {u.unit_id: u.landed_tasks for u in outcome.units} == {"S-1": ["S-1"], "P": ["T-2"]}
    assert [e.tasks for e in _events(outcome.events_path) if isinstance(e, KeptLaneGoneEvent)] == [["T-1"]]
    # the session T-2 parked in wrote to the removed lane: T-2 goes on in a new one
    assert harness.sessions()[-1] == ("T-2", None)
    unit_run = _unit_runs(outcome)["P"]
    assert [e.session_id for e in unit_run.read_events() if isinstance(e, StartDroppedEvent)] == ["s-T-2"]
