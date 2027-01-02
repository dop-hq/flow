"""`dop run` and `dop plan` take `--prefer` and `--route <key>=<accounts>[:<prefer>]`: they replace the
accounts and the preference of the policy's routes for the first choice of an account in one run. A
session that has an account keeps it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, SessionBoundEvent
from dopflow.protocols import EventCallback, RateWindow, RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter, accounts_cap
from dopflow.scheduler import Scheduler
from dopflow.schema import PolicySpec, RouteOverride, WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

NOW = 1_700_000_000.0
STOP = {"five_hour": 0.95, "seven_day": 0.95}


def _policy(**extra: Any) -> PolicySpec:
    """Three accounts; `review` takes acct-b first, `task:standard` acct-a first."""
    return PolicySpec.model_validate(
        {
            "accounts": {n: {"harness": "claude", "stop_at": STOP} for n in ("acct-a", "acct-b", "acct-c")},
            "routes": {
                "task:standard": {"accounts": ["acct-a", "acct-b"], "prefer": "order"},
                "review": {"accounts": ["acct-b", "acct-a"], "prefer": "least-busy"},
            },
            **extra,
        }
    )


def _router(override: RouteOverride | None = None, spec: PolicySpec | None = None) -> PolicyRouter:
    return PolicyRouter(spec or _policy(), clock=lambda: NOW, adapter_of=lambda harness: None, route_override=override)


def _override(*routes: str, prefer: str | None = None, spec: PolicySpec | None = None) -> RouteOverride:
    return RouteOverride.parse(spec or _policy(), prefer=prefer, routes=list(routes))


STANDARD = RouteRequest(kind="task", tier="standard", task_id="TASK-1")
REVIEW = RouteRequest(kind="review", task_id="TASK-1")


# ------------------------------------------------------------------ parsing


def test_route_values_parse_into_accounts_and_an_optional_prefer() -> None:
    ov = _override("*=acct-c,acct-a", "review=acct-b:most-headroom", "task:standard=acct-a", prefer="order")
    assert ov.prefer == "order"
    assert ov.routes["*"].accounts == ["acct-c", "acct-a"] and ov.routes["*"].prefer is None
    assert ov.routes["review"].accounts == ["acct-b"] and ov.routes["review"].prefer == "most-headroom"
    # the key is opaque: a colon in it is part of the key
    assert ov.routes["task:standard"].accounts == ["acct-a"]
    assert ov.describe() == (
        "--prefer order --route *=acct-c,acct-a --route review=acct-b:most-headroom --route task:standard=acct-a"
    )


@pytest.mark.parametrize(
    ("prefer", "routes", "needles"),
    [
        ("cheapest", [], ["cheapest", "order", "least-busy", "least-headroom", "most-headroom"]),
        (None, ["*=acct-a,nope"], ["'nope'", "acct-a", "acct-b", "acct-c"]),
        (None, ["*=acct-a:cheapest"], ["cheapest", "order", "least-busy", "least-headroom", "most-headroom"]),
        (None, ["acct-a"], ["<key>=<accounts>[:<prefer>]"]),
        (None, ["=acct-a"], ["<key>=<accounts>[:<prefer>]"]),
        (None, ["review="], ["<key>=<accounts>[:<prefer>]"]),
        (None, ["review=acct-a,,acct-b"], ["empty account", "acct-c"]),
        (None, ["review=acct-a", "review=acct-b"], ["'review' is given twice"]),
    ],
)
def test_a_value_the_policy_does_not_allow_is_refused_and_names_the_allowed_ones(
    prefer: str | None, routes: list[str], needles: list[str]
) -> None:
    with pytest.raises(ValueError) as exc:
        RouteOverride.parse(_policy(), prefer=prefer, routes=routes)
    for needle in needles:
        assert needle in str(exc.value)


def test_an_opt_in_account_in_a_route_override_waits_for_allow_harness() -> None:
    spec = PolicySpec.model_validate(
        {"accounts": {"a": {"harness": "claude"}, "m": {"harness": "agy", "opt_in": True}}}
    )
    req = RouteRequest(kind="task", tier="standard")
    override = RouteOverride.parse(spec, routes=["*=m,a"])
    assert override.routes["*"].accounts == ["m", "a"]
    assert PolicyRouter(spec, route_override=override).candidates_for(req) == ["a"]
    allowed = RouteOverride.parse(spec, routes=["*=m,a"], allow_harnesses=["agy"])
    assert PolicyRouter(spec, route_override=allowed).candidates_for(req) == ["m", "a"]


# ------------------------------------------------------------------ the router


def test_prefer_replaces_policy_prefer_and_every_routes_own_prefer() -> None:
    base = _router()
    assert base.route_for(STANDARD) == (["acct-a", "acct-b"], "order")
    assert base.route_for(REVIEW) == (["acct-b", "acct-a"], "least-busy")
    router = _router(_override(prefer="most-headroom"))
    assert router.route_for(STANDARD) == (["acct-a", "acct-b"], "most-headroom")
    assert router.route_for(REVIEW) == (["acct-b", "acct-a"], "most-headroom")
    # no route: every account with the override's preference
    assert router.route_for(RouteRequest(kind="repair")) == (["acct-a", "acct-b", "acct-c"], "most-headroom")


def test_star_replaces_every_routes_accounts_and_a_named_key_wins_over_it() -> None:
    router = _router(_override("*=acct-c,acct-b", "review=acct-a:most-headroom"))
    assert router.route_for(STANDARD) == (["acct-c", "acct-b"], "order")  # accounts replaced, own prefer kept
    assert router.route_for(REVIEW) == (["acct-a"], "most-headroom")
    assert router.route_for(RouteRequest(kind="repair")) == (["acct-c", "acct-b"], "least-busy")
    assert router.resolve_route(STANDARD)[0] == "task:standard"
    assert router.resolve_route(REVIEW)[0] == "review"
    assert router.resolve_route(RouteRequest(kind="repair"))[0] is None


def test_a_route_prefer_wins_over_prefer_and_a_route_without_one_takes_prefer() -> None:
    router = _router(_override("*=acct-a,acct-b:least-headroom", "review=acct-b", prefer="most-headroom"))
    assert router.route_for(STANDARD)[1] == "least-headroom"
    assert router.route_for(REVIEW) == (["acct-b"], "most-headroom")


def test_a_named_key_the_policy_has_no_route_for_makes_one() -> None:
    router = _router(_override("security-review=acct-c"))
    assert router.route_for(RouteRequest(kind="security-review")) == (["acct-c"], "least-busy")
    assert router.route_for(STANDARD) == (["acct-a", "acct-b"], "order")


def test_the_use_up_a_subscription_case_sends_every_fresh_session_to_the_first_account_until_it_is_blocked() -> None:
    spec = _policy()
    router = _router(_override("*=acct-c,acct-a,acct-b", prefer="order", spec=spec), spec)
    for req in (STANDARD, REVIEW, RouteRequest(kind="repair")):
        dec = router.pick(req)
        assert dec.account == "acct-c" and dec.prefer == "order"
    # acct-c is blocked at its stop_at: the next account of the route takes over
    router.report_rate("acct-c", RateWindow(status="allowed", five_hour_util=0.96, seven_day_util=0.1))
    dec = router.pick(STANDARD)
    assert dec.account == "acct-a" and dec.route == "task:standard"
    # a full account is waited for, and skipped with `--on-busy fallback`
    capped = PolicySpec.model_validate(
        {
            "accounts": {
                "x": {"harness": "claude", "max_concurrent": 1},
                "y": {"harness": "claude"},
            },
            "routes": {"review": ["y", "x"]},
        }
    )
    for on_busy, accounts in ((None, ["x", None, None]), ("fallback", ["x", "y", "y"])):
        router = PolicyRouter(
            capped, clock=lambda: NOW, adapter_of=lambda harness: None,
            route_override=RouteOverride.parse(capped, prefer="order", routes=["*=x,y"], on_busy=on_busy),
        )
        assert [router.pick(REVIEW).account for _ in range(3)] == accounts
        router.release("x")


def test_the_decision_names_the_route_that_chose_the_account() -> None:
    router = _router(_override("*=acct-c"))
    dec = router.preview(STANDARD)
    assert (dec.account, dec.route, dec.prefer) == ("acct-c", "task:standard", "order")
    assert _router().preview(STANDARD).route == "task:standard"
    assert _router().preview(RouteRequest(kind="repair")).route is None


def test_an_experiment_arm_keeps_its_account_under_an_override() -> None:
    spec = _policy(
        experiments={
            "ab": {
                "applies_to": "task:standard",
                "arms": {"x": {"account": "acct-b", "weight": 1}, "y": {"account": "acct-b", "weight": 1}},
            }
        }
    )
    dec = _router(_override("*=acct-c", prefer="order", spec=spec), spec).pick(STANDARD)
    assert dec.account == "acct-b" and dec.experiment == "ab"


def test_the_override_caps_lanes_by_the_accounts_a_star_route_leaves() -> None:
    spec = PolicySpec.model_validate(
        {
            "accounts": {
                "a": {"harness": "claude", "max_concurrent": 1},
                "b": {"harness": "claude", "max_concurrent": 2},
                "c": {"harness": "claude", "max_concurrent": 4},
            },
        }
    )
    assert accounts_cap(PolicyRouter(spec)) == 7

    def cap(*routes: str) -> int | None:
        return accounts_cap(PolicyRouter(spec, route_override=RouteOverride.parse(spec, routes=list(routes))))

    assert cap("*=a") == 1
    assert cap("*=c,a") == 5
    assert cap("review=a") == 7  # the other routes still use every account
    assert cap("*=a", "review=b") == 3
    # --harness picks accounts by harness and ignores the route
    assert accounts_cap(PolicyRouter(spec, route_override=RouteOverride.parse(spec, routes=["*=a"])), "claude") == 7


# ------------------------------------------------------------------ journal and sessions


def _wf() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "override",
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task:standard)", "prompt": "do work"},
                "review": {"type": "agent", "requires": "llm(review)", "prompt": "review work"},
            },
            "flows": {"build": [{"use": "impl"}, {"use": "review"}]},
        }
    )


def _engine(tmp_path: Path, router: PolicyRouter) -> tuple[StepEngine, list[SessionRequest]]:
    requests: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        requests.append(req)
        return SessionResult(ok=True, session_id=req.resume_session_id or f"sess-{len(requests)}", text="done")

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        return ExecResult(0)

    engine = StepEngine(
        _wf(),
        runs_dir=tmp_path / "runs",
        router=router,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=ok_exec,
        sleep_fn=Clock().sleep,
    )
    return engine, requests


def test_run_started_journals_the_override_and_node_started_the_route_and_prefer(tmp_path: Path) -> None:
    override = _override("*=acct-c,acct-a", prefer="order")
    engine, _ = _engine(tmp_path, _router(override))
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    events = EventJournal(outcome.events_path.parent).read_events()
    (started,) = [e for e in events if isinstance(e, RunStartedEvent)]
    assert started.route_override == override
    raw = json.loads(outcome.events_path.read_text(encoding="utf-8").splitlines()[0])
    assert raw["route_override"]["prefer"] == "order"
    assert raw["route_override"]["routes"]["*"]["accounts"] == ["acct-c", "acct-a"]
    nodes = [e for e in events if isinstance(e, NodeStartedEvent)]
    assert [(e.step_id, e.account, e.route, e.prefer) for e in nodes] == [
        ("impl", "acct-c", "task:standard", "order"),
        ("review", "acct-c", "review", "order"),
    ]


def test_a_run_without_options_journals_no_override(tmp_path: Path) -> None:
    engine, _ = _engine(tmp_path, _router())
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    raw = json.loads(outcome.events_path.read_text(encoding="utf-8").splitlines()[0])
    assert raw.get("route_override") is None


def test_a_resumed_session_and_a_started_unit_keep_their_account_and_the_resume_event_journals_the_override(
    tmp_path: Path,
) -> None:
    # impl ran on acct-b before the run stopped; the override would send it to acct-c
    journal = EventJournal(tmp_path / "runs" / "20261211-1000-aaaa")
    journal.append(RunStartedEvent(run_id="20261211-1000-aaaa", workflow="override", entry="build", only_task="TASK-1"))
    journal.append(
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", module="impl", node_type="agent", task_id="TASK-1",
            account="acct-b", harness="claude", model="opus", route="task:standard", prefer="order",
        )
    )
    journal.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-1", session_id="sess-1"))

    override = _override("*=acct-c", prefer="order")
    engine, requests = _engine(tmp_path, _router(override))
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True and outcome.ok, outcome.error
    events = EventJournal(outcome.events_path.parent).read_events()
    resume = [e for e in events if isinstance(e, RunStartedEvent)][-1]
    assert resume.resumed is True and resume.route_override == override
    nodes = [e for e in events if isinstance(e, NodeStartedEvent)]
    resumed, review = nodes[-2], nodes[-1]
    assert (resumed.step_id, resumed.account, resumed.switch_mode) == ("impl", "acct-b", "continue")
    assert requests[0].resume_session_id == "sess-1"
    assert (review.step_id, review.account, review.route) == ("review", "acct-c", "review")
    assert requests[1].resume_session_id is None


# ------------------------------------------------------------------ the scheduler and a wave run


def _board(path: Path, *ids: str) -> Any:
    items = [{"id": i, "title": i, "status": "ready"} for i in ids]
    path.write_text(yaml.safe_dump({"tasks": items}), encoding="utf-8")
    return FakeTaskProvider(items)


def _scheduler_engine(tmp_path: Path, tasks: Any, router: PolicyRouter, calls: list[str]) -> StepEngine:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        calls.append(req.env["DOP_TASK_ID"])
        await asyncio.sleep(0.02)
        return SessionResult(ok=True, session_id=f"s-{len(calls)}", text="done")

    async def ok_exec(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        return ExecResult(0, stdout="ok")

    wf = WorkflowSpec.model_validate(
        {
            "name": "sched",
            "entry": "build",
            "scheduler": {"concurrency": 3},
            "tasks": {"provider": "yaml", "transitions": {"failure": {"to": "blocked"}}},
            "modules": {
                "impl": {"type": "agent", "requires": "llm(task)", "prompt": "Implement {{task.id}}"},
                "commit": {"type": "exec", "cmd": "echo {{task.id}}"},
            },
            "flows": {"build": [{"use": "impl"}, {"use": "commit"}]},
        }
    )
    return StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=router,
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: FakeHarness(name, handler),
        exec_runner=ok_exec,
    )


def _sched_policy() -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {
                "small": {"harness": "claude", "max_concurrent": 1},
                "big": {"harness": "claude", "max_concurrent": 3},
            },
            "routes": {"task": ["small", "big"]},
        }
    )


def test_the_scheduler_caps_its_lanes_by_the_accounts_the_overridden_routes_leave(tmp_path: Path) -> None:
    spec = _sched_policy()
    tasks = _board(tmp_path / "tasks.yaml", "T-1", "T-2", "T-3")
    plain = _scheduler_engine(tmp_path, tasks, PolicyRouter(spec), [])
    assert Scheduler(plain, tasks=tasks).lanes() == 3
    only_small = PolicyRouter(spec, route_override=RouteOverride.parse(spec, routes=["*=small"]))
    assert Scheduler(_scheduler_engine(tmp_path, tasks, only_small, []), tasks=tasks).lanes() == 1


def test_the_scheduler_passes_the_override_to_every_lanes_unit_run(tmp_path: Path) -> None:
    spec = _sched_policy()
    tasks = _board(tmp_path / "tasks.yaml", "T-1", "T-2", "T-3")
    override = RouteOverride.parse(spec, prefer="order", routes=["*=big"])
    calls: list[str] = []
    engine = _scheduler_engine(tmp_path, tasks, PolicyRouter(spec, route_override=override), calls)
    outcome = asyncio.run(Scheduler(engine, tasks=tasks).run())
    assert outcome.ok and sorted(calls) == ["T-1", "T-2", "T-3"]
    runs = sorted((tmp_path / "runs").glob("2*"))
    assert len(runs) == 3
    for run in runs:
        events = EventJournal(run).read_events()
        assert [e.route_override for e in events if isinstance(e, RunStartedEvent)] == [override]
        assert [(e.account, e.route, e.prefer) for e in events if isinstance(e, NodeStartedEvent) and e.account] == [
            ("big", "task", "order")
        ]


@pytest.mark.usefixtures("pool_order")
def test_a_wave_run_passes_the_override_to_its_unit_runs(tmp_path: Path) -> None:
    from test_wave import Execs, _data, _tasks, _unit_runs, _wave
    from test_wave import FakeHarness as WaveHarness

    spec = _sched_policy()
    override = RouteOverride.parse(spec, prefer="order", routes=["*=big"])
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    engine = StepEngine(
        WorkflowSpec.model_validate(_data()),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(spec, route_override=override),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path / "lanes", shared=False),
        harness_factory=lambda name: WaveHarness(),
        exec_runner=Execs(),
    )
    outcome = _wave(engine)
    assert outcome.ok, outcome.error
    wave_events = EventJournal(outcome.events_path.parent).read_events()
    assert [e.route_override for e in wave_events if isinstance(e, RunStartedEvent)] == [override]
    runs = _unit_runs(outcome)
    assert set(runs) == {"T-1", "T-2"}
    for journal in runs.values():
        events = journal.read_events()
        assert [e.route_override for e in events if isinstance(e, RunStartedEvent)] == [override]
        assert [e.account for e in events if isinstance(e, NodeStartedEvent) and e.account] == ["big"]


# ------------------------------------------------------------------ the commands


def _files(tmp_path: Path) -> tuple[Path, Path]:
    wf = tmp_path / "wf.yaml"
    wf.write_text(json.dumps(_wf().model_dump(mode="json")), encoding="utf-8")
    pol = tmp_path / "policy.yaml"
    pol.write_text(json.dumps(_policy().model_dump(mode="json")), encoding="utf-8")
    return wf, pol


def _plan(tmp_path: Path, *args: str) -> Any:
    wf, pol = _files(tmp_path)
    return CliRunner().invoke(
        app,
        ["plan", str(wf), "--policy", str(pol), "--only", "TASK-7", "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs"), *args],
        env={"COLUMNS": "300"},
    )


def test_dop_plan_shows_the_overridden_routes_and_the_account_they_choose(tmp_path: Path) -> None:
    res = _plan(tmp_path, "--route", "*=acct-c,acct-a", "--route", "review=acct-b:most-headroom", "--prefer", "order")
    assert res.exit_code == 0, res.output
    assert "Route override for this run: --prefer order --route *=acct-c,acct-a" in " ".join(res.output.split())
    rows = {
        line.split("│")[1].strip(): line
        for line in res.output.splitlines()
        if line.startswith(("│ review", "│ task:standard", "│ *"))
    }
    assert "acct-c, acct-a (--route)" in rows["task:standard"] and "order (--prefer)" in rows["task:standard"]
    assert "acct-b (--route)" in rows["review"] and "most-headroom (--route)" in rows["review"]
    assert "acct-c, acct-a (--route)" in rows["*"]
    # the planned nodes are routed by the override
    assert "acct-c (claude:" in res.output and "by order" in res.output and "acct-b (claude:" in res.output


def test_dop_plan_without_options_shows_the_policy_routes_only(tmp_path: Path) -> None:
    res = _plan(tmp_path)
    assert res.exit_code == 0, res.output
    assert "Route override" not in res.output and "(--route)" not in res.output and "(--prefer)" not in res.output


@pytest.mark.parametrize("command", ["plan", "run", "resume"])
@pytest.mark.parametrize(
    ("args", "needles"),
    [
        (["--prefer", "cheapest"], ["cheapest", "order", "least-busy", "least-headroom", "most-headroom"]),
        (["--route", "*=acct-a,nope"], ["nope", "acct-a", "acct-b", "acct-c"]),
        (["--route", "*=acct-a:cheapest"], ["cheapest", "order", "least-busy", "least-headroom", "most-headroom"]),
        (["--route", "acct-a"], ["<key>=<accounts>[:<prefer>]"]),
        (["--allow-harness", "claude"], ["no account on the harness 'claude' is opt_in", "none"]),
    ],
)
def test_a_value_the_policy_does_not_allow_stops_the_command(
    tmp_path: Path, command: str, args: list[str], needles: list[str]
) -> None:
    wf, pol = _files(tmp_path)
    extra = ["--only", "TASK-7"] if command != "resume" else ["--tasks", str(tmp_path / "tasks.yaml")]
    if command == "resume":
        _board(tmp_path / "tasks.yaml", "TASK-7")
    res = CliRunner().invoke(
        app,
        [command, str(wf), "--policy", str(pol), *extra, "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs"), *args],
        env={"COLUMNS": "400"},
    )
    assert res.exit_code == 1
    text = " ".join(res.output.split())
    for needle in needles:
        assert needle in text
    assert not (tmp_path / "runs").exists() or not list((tmp_path / "runs").glob("2*"))


def test_the_options_need_a_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dopflow.cli.DEFAULT_POLICY_PATH", tmp_path / "none.yaml")
    wf, _ = _files(tmp_path)
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--only", "TASK-7", "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"),
         "--harness", "claude", "--prefer", "order"],
        env={"COLUMNS": "400"},
    )
    assert res.exit_code == 1
    assert "no policy is in effect" in " ".join(res.output.split())


def test_a_detached_scheduler_gets_the_options_it_was_started_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf, pol = _files(tmp_path)
    _board(tmp_path / "tasks.yaml", "T-1")
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--detach", "--policy", str(pol), "--prefer", "order", "--route", "*=acct-c,acct-a",
         "--route", "review=acct-b:most-headroom", "--tasks", str(tmp_path / "tasks.yaml"),
         "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    argv = argvs[0]
    assert argv[argv.index("--prefer") + 1] == "order"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--route"] == ["*=acct-c,acct-a", "review=acct-b:most-headroom"]

    # a value the policy does not allow stops the detaching command before it starts a process
    argvs.clear()
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--detach", "--policy", str(pol), "--route", "*=nope", "--tasks", str(tmp_path / "tasks.yaml"),
         "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 1 and argvs == []


def test_allow_harness_reaches_dop_plan_and_a_detached_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf, _ = _files(tmp_path)
    spec = _policy()
    spec.accounts["acct-c"].opt_in = True
    spec.routes["task:standard"].accounts = ["acct-c", "acct-a"]
    pol = tmp_path / "opt-in-policy.yaml"
    pol.write_text(json.dumps(spec.model_dump(mode="json")), encoding="utf-8")
    res = _plan(tmp_path, "--policy", str(pol))
    assert res.exit_code == 0, res.output
    assert "acct-c (opt_in), acct-a" in res.output and "acct-a (claude:" in res.output
    res = _plan(tmp_path, "--allow-harness", "claude", "--policy", str(pol))
    assert res.exit_code == 0, res.output
    assert "Route override for this run: --allow-harness claude" in " ".join(res.output.split())
    assert "acct-c (--allow-harness), acct-a" in res.output and "acct-c (claude:" in res.output

    _board(tmp_path / "tasks.yaml", "T-1")
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    res = CliRunner().invoke(
        app,
        ["run", str(wf), "--detach", "--policy", str(pol), "--allow-harness", "claude",
         "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    argv = argvs[0]
    assert argv[argv.index("--allow-harness") + 1] == "claude"


def test_dop_validate_warns_about_an_opt_in_account_no_route_lists(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\nmodules:\n  hello:\n    type: exec\n    cmd: echo\n"
        "flows:\n  build:\n    - use: hello\n",
        encoding="utf-8",
    )
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        "accounts:\n  a: {harness: claude}\n  m: {harness: agy, opt_in: true}\nroutes:\n  review: [a]\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "400"})
    assert res.exit_code == 0, res.output
    assert "account 'm' is opt_in and no route lists it" in " ".join(res.output.split())
    pol.write_text(
        "accounts:\n  a: {harness: claude}\n  m: {harness: agy, opt_in: true}\nroutes:\n  review: [a, m]\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "400"})
    assert res.exit_code == 0, res.output
    assert "opt_in" not in res.output


def test_dop_resume_forwards_route_override_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf, _ = _files(tmp_path)
    spec = _policy()
    spec.accounts["acct-c"].opt_in = True
    spec.routes["task:standard"].accounts = ["acct-c", "acct-a"]
    pol = tmp_path / "opt-in-policy.yaml"
    pol.write_text(json.dumps(spec.model_dump(mode="json")), encoding="utf-8")
    _board(tmp_path / "tasks.yaml", "T-1")

    # detached resume passes --prefer, --route and --allow-harness to the child process
    argvs: list[list[str]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    res = CliRunner().invoke(
        app,
        ["resume", str(wf), "--detach", "--policy", str(pol), "--prefer", "order",
         "--route", "*=acct-c,acct-a", "--allow-harness", "claude",
         "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    argv = argvs[0]
    assert "resume" in argv
    assert argv[argv.index("--prefer") + 1] == "order"
    assert argv[argv.index("--route") + 1] == "*=acct-c,acct-a"
    assert argv[argv.index("--allow-harness") + 1] == "claude"

    # attached scheduler resume receives the override options
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr("dopflow.cli._schedule", lambda **kw: scheduled.append(kw))
    res = CliRunner().invoke(
        app,
        ["resume", str(wf), "--policy", str(pol), "--prefer", "order",
         "--route", "*=acct-c,acct-a", "--allow-harness", "claude",
         "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    assert scheduled[0]["prefer"] == "order"
    assert scheduled[0]["routes"] == ["*=acct-c,acct-a"]
    assert scheduled[0]["allow_harnesses"] == ["claude"]

    # wave resume receives the override options
    waved: list[dict[str, Any]] = []
    monkeypatch.setattr("dopflow.cli._is_wave_workflow", lambda _, **__: True)
    monkeypatch.setattr("dopflow.cli._run_wave", lambda **kw: waved.append(kw))
    res = CliRunner().invoke(
        app,
        ["resume", str(wf), "--policy", str(pol), "--prefer", "order",
         "--route", "*=acct-c,acct-a", "--allow-harness", "claude",
         "--tasks", str(tmp_path / "tasks.yaml"), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs")],
    )
    assert res.exit_code == 0, res.output
    assert waved[0]["prefer"] == "order"
    assert waved[0]["routes"] == ["*=acct-c,acct-a"]
    assert waved[0]["allow_harnesses"] == ["claude"]
    assert waved[0]["resume"] is True
