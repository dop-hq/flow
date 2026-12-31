"""A `parallel` step runs read-only agent modules at the same time and goes on once all have ended
(ADR-0013)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from test_limit_retry import T0, Clock, _limited
from test_task_transitions import FakeTasks
from typer.testing import CliRunner
from waits import until

from dopflow.cli import app
from dopflow.diagram import to_mermaid
from dopflow.engine import ExecResult, StepEngine, build_plan
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    ParallelEndedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    build_replay_log,
    format_event,
    members_now,
    members_text,
    node_key,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.run_read import workflow_read
from dopflow.scheduler import status_json
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider
from dopflow.validation import validate_workflow

MEMBERS = ["r-a", "r-b", "r-c", "r-d"]
RESET = 600  # within the default policy.wait_for_reset_up_to_min


def _data(members: list[str] = MEMBERS, *, step: dict[str, Any] | None = None, **modules: Any) -> dict[str, Any]:
    reviewers = {
        name: {
            "type": "agent",
            "access": "read-only",
            "requires": f"llm({name})",
            "on_blocked": "fail",
            "prompt": f"{name} of {{{{task.id}}}} after {{{{plan.note}}}}",
            "outputs": [f"{name}.findings"],
        }
        for name in members
    }
    findings = " ".join(f"{name}={{{{{name}.findings}}}}" for name in members)
    return {
        "name": "parallel-demo",
        "tasks": {"provider": "yaml"},
        "modules": {
            "plan": {"type": "exec", "cmd": "plan", "outputs": ["plan.note"]},
            **reviewers,
            "merge": {"type": "exec", "cmd": f"merge {findings} failed={{{{reviews.failed}}}}"},
            "spare": {"type": "exec", "cmd": "spare", "access": "read-only"},
            **modules,
        },
        "flows": {
            "build": [
                {"use": "plan"},
                {"id": "reviews", "type": "parallel", "modules": members, "into": "reviews.failed", **(step or {})},
                {"use": "merge"},
            ]
        },
    }


class Reviewers:
    """The sessions of the members. Each waits until `together` of them ran at once, then for its turn
    in `order`, and ends as `ends` says: findings, a `SessionResult`, or an exception to raise."""

    def __init__(self, *, together: int = 1, order: list[str] | None = None, ends: dict[str, Any] | None = None) -> None:
        self.together, self.order, self.ends = together, order or [], ends or {}
        self.requests: list[SessionRequest] = []
        self.ended: list[str] = []
        self.running = self.peak = 0

    @property
    def names(self) -> list[str]:
        return [r.prompt.split()[0] for r in self.requests]

    async def __call__(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        name = req.prompt.split()[0]
        self.requests.append(req)
        if on_event is not None:
            on_event({"type": "session", "session_id": req.resume_session_id or f"s-{name}"})
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await until(lambda: self.peak >= self.together, f"{self.together} sessions at once")
            before = self.order[: self.order.index(name)] if name in self.order else []
            await until(lambda: set(before) <= set(self.ended), f"{before} before {name}")
            end = self.ends.get(name, [])
            if isinstance(end, BaseException):
                raise end
            if isinstance(end, SessionResult):
                return end
            text = f'{{"{name}.findings": {end if isinstance(end, str) else "[]"}}}'
            return SessionResult(ok=True, session_id=f"s-{name}", text=text)
        finally:
            self.running -= 1
            self.ended.append(name)


def _policy(members: list[str], **account: Any) -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {
                f"acc-{m}": {"harness": "claude", "models": {m: "opus"}, **account} for m in members
            },
            "routes": {m: [f"acc-{m}"] for m in members},
        }
    )


def _engine(
    tmp_path: Path, sessions: Any, *, data: dict[str, Any] | None = None, router: PolicyRouter | None = None, clock: Clock | None = None
) -> tuple[StepEngine, list[str]]:
    clock = clock or Clock()
    commands: list[str] = []

    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        commands.append(cmd)
        return ExecResult(0, '{"plan.note": "planned"}' if cmd == "plan" else "")

    engine = StepEngine(
        WorkflowSpec.model_validate(data or _data()),
        runs_dir=tmp_path / "runs",
        router=router or PolicyRouter(_policy(MEMBERS), clock=clock),
        tasks=FakeTasks(),
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, sessions),
        exec_runner=run_exec,
        sleep_fn=clock.sleep,
    )
    return engine, commands


def _run(engine: StepEngine) -> Any:
    return asyncio.run(engine.run(only_task="TASK-1"))


def _events(outcome: Any) -> list[Any]:
    return EventJournal(outcome.events_path.parent).read_events()


def _ends(events: list[Any]) -> list[ParallelEndedEvent]:
    return [e for e in events if isinstance(e, ParallelEndedEvent)]


def _starts(events: list[Any]) -> list[tuple[str, int]]:
    return [(e.step_id, e.attempt) for e in events if isinstance(e, NodeStartedEvent) and e.node_type == "agent"]


ERROR = SessionResult(ok=False, end_kind="error", session_id="s-err", error="broken")


# ------------------------------------------------------------------ the walk


def test_the_members_run_at_once_and_the_next_step_reads_them_all(tmp_path: Path) -> None:
    sessions = Reviewers(together=4)
    engine, commands = _engine(tmp_path, sessions)

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    assert sessions.peak == 4
    assert commands[0] == "plan"
    assert len(commands) == 2 and "r-a='[]' r-b='[]' r-c='[]' r-d='[]' failed='[]'" in commands[1].replace("=[]", "='[]'")
    events = _events(outcome)
    (end,) = _ends(events)
    assert (end.outcome, end.attempts, end.failed) == ("ok", dict.fromkeys(MEMBERS, 1), [])
    assert {e.parallel for e in events if isinstance(e, NodeStartedEvent) and e.node_type == "agent"} == {"reviews"}
    assert "4 of 4 members delivered" in format_event(end)


def test_a_failed_member_stops_no_neighbour_and_is_listed(tmp_path: Path) -> None:
    sessions = Reviewers(order=["r-b", "r-a", "r-c", "r-d"], ends={"r-b": ERROR})
    engine, commands = _engine(tmp_path, sessions)

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    assert sorted(sessions.ended) == MEMBERS
    (end,) = _ends(_events(outcome))
    assert [(m.module, m.node, m.end_kind, m.error) for m in end.failed] == [("r-b", "build/r-b", "error", "broken")]
    assert '"module": "r-b"' in commands[-1] and "broken" in commands[-1]


@pytest.mark.parametrize("order", [MEMBERS, MEMBERS[::-1]])
def test_the_account_history_after_the_step_follows_the_list_not_the_speed(tmp_path: Path, order: list[str]) -> None:
    data = _data(last={"type": "agent", "requires": "llm(last)", "prompt": "last", "outputs": []})
    data["flows"]["build"].append({"use": "last"})
    policy = _policy([*MEMBERS, "last"]).model_dump(exclude_none=True, by_alias=True)
    policy["routes"] = {
        **{m: [f"acc-{m}"] for m in MEMBERS},
        "last": {"accounts": ["acc-last"], "after": {"acc-r-d": ["acc-r-a"]}},
    }
    policy["accounts"]["acc-r-a"]["models"]["last"] = "opus"
    sessions = Reviewers(together=4, order=order)
    engine, _ = _engine(
        tmp_path, sessions, data=data, router=PolicyRouter(PolicySpec.model_validate(policy), clock=Clock())
    )

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    last = next(e for e in _events(outcome) if isinstance(e, NodeStartedEvent) and e.step_id == "last")
    assert last.account == "acc-r-a"


def test_an_output_of_an_earlier_round_does_not_stand_in_for_a_failed_member(tmp_path: Path) -> None:
    data = _data(["r-a", "r-b"])
    data["modules"]["gate"] = {"type": "exec", "cmd": "gate"}
    data["flows"]["build"][2]["on_fail"] = {"goto": "plan", "max": 1}
    rounds: list[str] = []

    async def sessions(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        name = req.prompt.split()[0]
        rounds.append(name)
        if name == "r-b" and rounds.count("r-b") == 2:
            return ERROR
        return SessionResult(ok=True, session_id="s", text=f'{{"{name}.findings": [{{"severity": "low", "body": "old"}}]}}')

    engine, commands = _engine(tmp_path, sessions, data=data, router=PolicyRouter(_policy(["r-a", "r-b"]), clock=Clock()))
    inner = engine.exec_runner

    async def run_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        res = await inner(cmd, cwd, env)
        return ExecResult(1) if cmd.startswith("merge") and sum(c.startswith("merge") for c in commands) == 1 else res

    engine.exec_runner = run_exec
    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    first, second = [c for c in commands if c.startswith("merge")]
    assert first.count("old") == 2 and second.count("old") == 1


def test_members_queue_for_the_slots_of_one_account(tmp_path: Path) -> None:
    policy = PolicySpec.model_validate(
        {
            "accounts": {"one": {"harness": "claude", "max_concurrent": 2, "models": dict.fromkeys(MEMBERS, "opus")}},
            "routes": {m: ["one"] for m in MEMBERS},
        }
    )
    sessions = Reviewers(together=2)
    engine, _ = _engine(tmp_path, sessions, router=PolicyRouter(policy, clock=Clock()))

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    assert (sessions.peak, len(sessions.ended)) == (2, 4)
    assert _ends(_events(outcome))[0].failed == []


# ------------------------------------------------------------------ min, quota and errors


def test_too_few_members_for_errors_alone_fail_the_flow(tmp_path: Path) -> None:
    engine, commands = _engine(
        tmp_path, Reviewers(ends={"r-a": ERROR, "r-b": ERROR, "r-c": ERROR}), data=_data(step={"min": 2})
    )

    outcome = _run(engine)

    assert outcome.ok is False and outcome.parked is False
    assert "1 of 4 members delivered, min is 2" in (outcome.error or "")
    assert _ends(_events(outcome))[0].outcome == "failed"
    assert commands == ["plan"]


def test_min_zero_goes_on_without_any_member(tmp_path: Path) -> None:
    clock = Clock()
    router = PolicyRouter(_policy(MEMBERS), clock=clock)
    for m in MEMBERS:
        router.report_limit(f"acc-{m}", resets_at=int(T0) + RESET)
    engine, commands = _engine(tmp_path, Reviewers(), data=_data(step={"min": 0}), router=router, clock=clock)

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    assert clock.slept == [] and len(commands) == 2


def test_too_few_members_for_a_quota_wait_for_the_first_reset_and_run_the_failed_ones_again(tmp_path: Path) -> None:
    clock = Clock()
    router = PolicyRouter(_policy(MEMBERS), clock=clock)
    router.report_limit("acc-r-a", resets_at=int(T0) + 2 * RESET)
    router.report_limit("acc-r-b", resets_at=int(T0) + RESET)
    sessions = Reviewers(ends={"r-c": ERROR})
    engine, commands = _engine(tmp_path, sessions, data=_data(step={"min": 2}), router=router, clock=clock)

    outcome = _run(engine)

    assert outcome.ok is True, outcome.error
    events = _events(outcome)
    first, second = _ends(events)
    assert (first.outcome, first.account, [m.module for m in first.failed]) == ("waits", "acc-r-b", ["r-a", "r-b", "r-c"])
    assert RESET <= sum(clock.slept) < 2 * RESET
    # the delivered member is not run again, the member with an error is
    assert sessions.names.count("r-d") == 1 and sessions.names.count("r-c") == 2 and sessions.names.count("r-b") == 1
    assert second.outcome == "ok" and second.attempts == {"r-a": 2, "r-b": 2, "r-c": 2, "r-d": 1}
    assert [m.module for m in second.failed] == ["r-a", "r-c"]
    assert len(commands) == 2


def test_a_reset_beyond_the_wait_parks_the_run_and_a_resume_runs_only_the_failed_ones(tmp_path: Path) -> None:
    clock = Clock()
    router = PolicyRouter(_policy(MEMBERS), clock=clock)
    for m in MEMBERS[:3]:
        router.report_limit(f"acc-{m}", resets_at=int(T0) + 90_000)
    engine, commands = _engine(tmp_path, Reviewers(), data=_data(step={"min": 2}), router=router, clock=clock)

    outcome = _run(engine)

    assert outcome.parked is True
    assert (outcome.parked_account, commands) == ("acc-r-a", ["plan"])
    again = Reviewers(together=3)
    engine, commands = _engine(tmp_path, again, data=_data(step={"min": 2}))
    resumed = _run(engine)

    assert resumed.ok is True and resumed.resumed is True, resumed.error
    assert sorted(again.names) == ["r-a", "r-b", "r-c"]
    assert len(commands) == 1 and commands[0].startswith("merge")


def test_the_step_waits_out_at_most_limit_retries_resets(tmp_path: Path) -> None:
    clock = Clock()
    policy = _policy(["r-a"])
    policy.policy.limit_retries = 2
    calls: list[int] = []

    async def always_limited(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        calls.append(1)
        return _limited("s-limit", 900 * len(calls))

    engine, _ = _engine(
        tmp_path, always_limited, data=_data(["r-a"]), router=PolicyRouter(policy, clock=clock), clock=clock
    )
    outcome = _run(engine)

    assert outcome.ok is False and outcome.parked is False
    assert [e.outcome for e in _ends(_events(outcome))] == ["waits", "waits", "failed"]


# ------------------------------------------------------------------ resume


@pytest.mark.parametrize("finished", [0, 1, 3])
def test_a_resume_keeps_finished_members_and_continues_the_others(tmp_path: Path, finished: int) -> None:
    done, open_ = MEMBERS[::-1][:finished], MEMBERS[::-1][finished:]
    stop = {m: asyncio.CancelledError() for m in open_[:1]}
    first = Reviewers(together=4, order=[*done, *open_], ends={**stop})

    async def sessions(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        name = req.prompt.split()[0]
        if name in open_[1:]:  # still running when the run stops
            first.requests.append(req)
            assert on_event is not None
            on_event({"type": "session", "session_id": f"s-{name}"})
            first.running += 1
            first.peak = max(first.peak, first.running)
            await asyncio.Event().wait()
        return await first(req, on_event)

    engine, _ = _engine(tmp_path, sessions)

    async def stopped() -> None:
        running = asyncio.create_task(engine.run(only_task="TASK-1"))
        await until(lambda: open_[0] in first.ended, "the first open member to stop")
        running.cancel()
        await running

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(stopped())

    again = Reviewers(together=len(open_))
    engine, commands = _engine(tmp_path, again)
    outcome = _run(engine)

    assert outcome.ok is True and outcome.resumed is True, outcome.error
    assert {r.prompt.split()[0]: r.resume_session_id for r in again.requests} == {m: f"s-{m}" for m in open_}
    assert len(commands) == 1 and "failed=" in commands[0]
    (end,) = _ends(_events(outcome))
    assert end.attempts == dict.fromkeys(MEMBERS, 1)


def test_a_member_that_waits_for_its_quota_parks_the_run_after_its_neighbours_ended(tmp_path: Path) -> None:
    data = _data()
    del data["modules"]["r-a"]["on_blocked"]
    router = PolicyRouter(_policy(MEMBERS), clock=Clock())
    router.report_limit("acc-r-a", resets_at=int(T0) + 90_000)
    first = Reviewers()
    engine, _ = _engine(tmp_path, first, data=data, router=router)

    outcome = _run(engine)

    assert outcome.parked is True and outcome.parked_account == "acc-r-a"
    assert sorted(first.ended) == ["r-b", "r-c", "r-d"]
    again = Reviewers()
    engine, _ = _engine(tmp_path, again, data=data)
    assert _run(engine).ok is True
    assert again.names == ["r-a"]


def test_a_resumed_member_reads_the_state_the_step_started_on(tmp_path: Path) -> None:
    # the prompt of r-a names the outputs section, which holds a neighbour's value once it is delivered
    first = Reviewers(together=2, order=["r-b", "r-a"], ends={"r-a": asyncio.CancelledError()})
    router = PolicyRouter(_policy(["r-a", "r-b"]), clock=Clock())
    engine, _ = _engine(tmp_path, first, data=_data(["r-a", "r-b"]), router=router)
    seen: list[dict[str, Any]] = []
    with pytest.raises(asyncio.CancelledError):
        _run(engine)
    engine, _ = _engine(
        tmp_path, Reviewers(), data=_data(["r-a", "r-b"]), router=PolicyRouter(_policy(["r-a", "r-b"]), clock=Clock())
    )
    execute = engine._execute_module

    async def watched(run: Any, **kwargs: Any) -> Any:
        if kwargs["step_id"] == "r-a":
            seen.append(dict(run.outputs))
        return await execute(run, **kwargs)

    engine._execute_module = watched  # type: ignore[method-assign]
    assert _run(engine).ok is True
    assert seen == [{"plan.note": "planned"}]


def _start(name: str, attempt: int = 1) -> NodeStartedEvent:
    return NodeStartedEvent(
        node_id=f"build/{name}", flow="build", step_id=name, module=name, node_type="agent", task_id="T",
        attempt=attempt, account="x", harness="claude", model="opus", parallel="reviews",
    )


def _end(*failed: str, outcome: Any) -> ParallelEndedEvent:
    return ParallelEndedEvent(
        node_id="build/reviews", task_id="T", flow="build", step_id="reviews", attempts={"r-a": 1, "r-b": 1, "r-c": 1},
        failed=[{"module": m, "node": f"build/{m}", "end_kind": "error"} for m in failed],
        min=3, into="reviews.failed", outcome=outcome,
    )  # type: ignore[arg-type]


@pytest.mark.parametrize("last", ["r-a", "r-b", "r-c"])
def test_a_resumed_wave_run_runs_every_failed_member_again_whichever_ended_last(last: str) -> None:
    ended = {
        "r-a": NodeFailedEvent(node_id="build/r-a", task_id="T", end_kind="error", error="x"),
        "r-b": NodeFailedEvent(node_id="build/r-b", task_id="T", end_kind="error", error="x"),
        "r-c": NodeCompletedEvent(node_id="build/r-c", task_id="T"),
    }
    order = sorted(ended, key=lambda m: m == last)
    log = build_replay_log(
        [
            RunStartedEvent(run_id="w", workflow="w", entry="build", wave_units=["T"]),
            *(_start(m) for m in ended),
            *(ended[m] for m in order),
            _end("r-a", "r-b", outcome="failed"),
            RunCompletedEvent(run_id="w", ok=False),
            RunStartedEvent(run_id="w", workflow="w", entry="build", wave_units=["T"], resumed=True),
        ]
    )
    again = {m: [r.retried for r in log.executions[node_key(f"build/{m}", "T")]] for m in ended}
    assert again == {"r-a": [True, False], "r-b": [True, False], "r-c": [False]}


# ------------------------------------------------------------------ status


def test_the_state_names_every_running_member_and_what_each_waits_for(tmp_path: Path) -> None:
    policy = PolicySpec.model_validate(
        {
            "accounts": {"one": {"harness": "claude", "max_concurrent": 2, "models": dict.fromkeys(MEMBERS, "opus")}},
            "routes": {m: ["one"] for m in MEMBERS},
        }
    )
    release = asyncio.Event()

    async def sessions(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        await release.wait()
        return SessionResult(ok=True, session_id="s", text=f'{{"{req.prompt.split()[0]}.findings": []}}')

    engine, _ = _engine(tmp_path, sessions, router=PolicyRouter(policy, clock=Clock()))

    async def run() -> Any:
        running = asyncio.create_task(engine.run(only_task="TASK-1"))
        journal = None

        def two_run() -> bool:
            nonlocal journal
            found = list((tmp_path / "runs").glob("*/events.jsonl"))
            journal = EventJournal(found[0].parent) if found else None
            return journal is not None and len(_starts(journal.read_events())) == 2

        await until(two_run, "two members to run")
        assert journal is not None
        state = journal.reconstruct()
        (unit,) = status_json(tmp_path / "runs")["units"]
        shown = CliRunner().invoke(app, ["status", "--runs-dir", str(tmp_path / "runs")]).output
        release.set()
        await running
        return state, unit, shown, journal.reconstruct()

    during, unit, shown, after = asyncio.run(run())
    assert [(m["node_id"], m["status"]) for m in unit["members"]] == [
        ("build/r-a", "running"), ("build/r-b", "running"), ("build/r-c", "waiting"), ("build/r-d", "waiting"),
    ]
    assert "lock_wait" not in unit and "slot of account 'one'" in unit["members"][2]["waiting"]
    assert "Parallel: r-a, r-b running" in shown
    members = members_now(during)
    assert [m.node_id for m in members if m.status == "running"] == ["build/r-a", "build/r-b"]
    assert "r-a, r-b running" in members_text(members)
    assert members_now(after) == []


def test_a_restarted_member_leaves_its_finished_neighbours_in_the_state(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "r")
    for ev in [
        RunStartedEvent(run_id="r", workflow="w", entry="build"), _start("r-a"), _start("r-b"),
        NodeCompletedEvent(node_id="build/r-b", task_id="T"), _start("r-a"),
    ]:
        journal.append(ev)
    state = journal.reconstruct()
    assert {r.step_id: r.status for r in state.nodes.values()} == {"r-a": "running", "r-b": "completed"}


# ------------------------------------------------------------------ validation and reading


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["modules"]["r-a"].update(access="worktree-write"), "no agent module with access: read-only"),
        (lambda d: d["flows"]["build"][1].update(modules=["r-a", "spare"]), "no agent module with access: read-only"),
        (lambda d: d["flows"]["build"][1].update(modules=["r-a", "nope"]), "'nope' is not a module"),
        (lambda d: d["flows"]["build"][1].update(modules=["r-a", "r-a"]), "lists module 'r-a' twice"),
        (lambda d: d["modules"]["r-b"].update(outputs=["r-a.findings"]), "both declare output 'r-a.findings'"),
        (lambda d: d["modules"]["r-b"].update(prompt="{{history.r-a.findings}}"), "which runs at the same time"),
        (lambda d: d["flows"]["build"][1].update(into="plan.note"), "an output a module declares"),
        (lambda d: d["flows"]["build"][1].update(min=5), "min 5 is more than its 4 modules"),
        (lambda d: d["flows"]["build"][1].update(lock="x"), "takes no lock"),
        (lambda d: d["flows"]["build"][1].update(on_fail={"goto": "plan", "max": 1}), "takes no on_fail"),
        (lambda d: d["flows"]["build"][1].pop("into"), "requires 'id', 'modules', and 'into'"),
        (lambda d: d["flows"]["build"][2].update(min=1), "only a parallel step takes these"),
        (lambda d: d["flows"]["build"].append({"use": "r-a"}), "duplicate step id 'r-a'"),
        (lambda d: d["flows"]["build"].insert(0, {"use": "r-a"}), "which another step of the flow is"),
    ],
)
def test_a_step_that_cannot_run_in_parallel_fails_validation(change: Any, message: str) -> None:
    data = _data()
    change(data)
    with pytest.raises(ValidationError, match=message):
        WorkflowSpec.model_validate(data)


def test_validate_reads_the_prompt_files_of_the_members(tmp_path: Path) -> None:
    (tmp_path / "b.md").write_text("Read {{r-a.findings}}.", encoding="utf-8")
    data = _data()
    data["modules"]["r-b"]["prompt"] = "b.md"
    report = validate_workflow(WorkflowSpec.model_validate(data), tmp_path)
    assert any("reads output 'r-a.findings' of module 'r-a', which runs at the same time" in e for e in report.errors)
    assert not validate_workflow(WorkflowSpec.model_validate(_data()), tmp_path).errors


def test_the_plan_the_diagram_and_the_read_model_show_the_members() -> None:
    wf = WorkflowSpec.model_validate(_data(step={"min": 2}))
    steps = build_plan(wf, router=PolicyRouter(_policy(MEMBERS), clock=Clock())).steps
    assert [s.step_id for s in steps] == ["plan", "reviews", *MEMBERS, "merge"]
    assert steps[1].edges == ["at least 2 of 4: r-a, r-b, r-c, r-d"]
    assert [s.account for s in steps[2:6]] == [f"acc-{m}" for m in MEMBERS]
    assert "reviews (parallel, min 2)<br/>r-a<br/>r-b" in to_mermaid(wf)
    step = workflow_read(_data()).flows["build"][1]
    assert (step.type, step.modules, step.min, step.into) == ("parallel", MEMBERS, 1, "reviews.failed")


@pytest.mark.parametrize("crash", [False, True])
def test_second_pass_after_a_quota_wait_does_not_reuse_first_pass_parallel_end(tmp_path: Path, crash: bool) -> None:
    class Dead(BaseException):
        pass

    clock = Clock()
    router = PolicyRouter(_policy(MEMBERS), clock=clock)
    router.report_limit("acc-r-a", resets_at=int(T0) + RESET)
    data = _data(step={"min": 4})
    first = _run(_engine(tmp_path, Reviewers(), data=data, router=router, clock=clock)[0])
    assert first.ok
    if crash:
        with pytest.raises(Dead):
            asyncio.run(_engine(tmp_path, Reviewers(ends={"r-b": Dead()}), data=data)[0].run(only_task="TASK-1", run_id=first.run_id))
    second = asyncio.run(_engine(tmp_path, Reviewers(), data=data)[0].run(only_task="TASK-1", run_id=first.run_id))
    assert second.ok


def test_second_pass_with_too_few_members_fails_instead_of_reusing_first_pass_end(tmp_path: Path) -> None:
    data = _data(step={"min": 4})
    first = _run(_engine(tmp_path, Reviewers(), data=data)[0])
    assert first.ok
    second = asyncio.run(
        _engine(tmp_path, Reviewers(ends={"r-a": ERROR, "r-b": ERROR}), data=data)[0].run(
            only_task="TASK-1", run_id=first.run_id
        )
    )
    assert not second.ok
