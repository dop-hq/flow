"""`on_busy` says what a route does while a preferred account with quota left has no free slot: `wait`
(the default) waits for a slot, `fallback` goes on to the later accounts and the route's `fallback`.
`--on-busy` of `dop run`, `dop resume` and `dop plan` replaces it for one run."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_route_override import _board, _engine, _files, _plan
from test_route_override import _policy as _route_policy
from test_route_override import _router as _route_router
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import EventJournal, LockHolder, RunStartedEvent
from dopflow.protocols import RateWindow, RouteRequest
from dopflow.routing import BusyDecision, PolicyRouter
from dopflow.schema import PolicySpec, RouteOverride

NOW = 1_700_000_000.0
REQ = RouteRequest(kind="task", tier="standard", task_id="TASK-1")
BLOCKED = RateWindow(five_hour_util=0.99, five_hour_resets_at=int(NOW) + 3600)
PEERS = ("least-busy", "least-headroom", "most-headroom")


def _policy(route: Any, **options: Any) -> PolicySpec:
    """Four accounts of one slot each and one route."""
    return PolicySpec.model_validate(
        {
            "accounts": {name: {"harness": "claude", "max_concurrent": 1} for name in "abcd"},
            "routes": {"task:standard": route},
            "policy": options,
        }
    )


def _router(spec: PolicySpec, *, busy: str = "", blocked: str = "", on_busy: str | None = None) -> PolicyRouter:
    """A router with the slot of each account in `busy` taken and the quota of each in `blocked` used up."""
    override = RouteOverride.parse(spec, on_busy=on_busy) if on_busy else None
    router = PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda harness: None, route_override=override)
    router._slots = None  # the routers of one test share no slots of the machine
    for name in busy:
        assert router.try_reserve(name)
    for name in blocked:
        router.report_rate(name, BLOCKED)
    return router


def _waits_on(router: PolicyRouter) -> tuple[str, ...]:
    """The accounts the next node waits for a slot of."""
    dec = router.pick(REQ)
    assert isinstance(dec, BusyDecision) and dec.busy and dec.account is None, dec
    return dec.full


# ------------------------------------------------------------------ the policy


def test_on_busy_defaults_to_wait_and_a_route_and_a_branch_set_their_own() -> None:
    assert _policy(["a"]).policy.on_busy == "wait"
    spec = _policy(
        {"accounts": ["a", "b"], "on_busy": "fallback", "after": {"c": ["b"], "d": {"accounts": ["b"], "on_busy": "wait"}}}
    )
    rows = {r.key: (r.on_busy, r.on_busy_from) for r in _router(spec).effective_routes()}
    assert rows == {
        "task:standard": ("fallback", "route"),
        "task:standard (after c)": ("fallback", "route"),
        "task:standard (after d)": ("wait", "route"),
    }
    (row,) = _router(_policy(["a"], on_busy="fallback")).effective_routes()
    assert (row.on_busy, row.on_busy_from) == ("fallback", "policy.on_busy")


@pytest.mark.parametrize(
    "bad",
    [
        {"policy": {"on_busy": "queue"}},
        {"routes": {"review": {"accounts": ["a"], "on_busy": "queue"}}},
        {"routes": {"review": {"accounts": ["a"], "after": {"a": {"accounts": ["a"], "on_busy": "queue"}}}}},
    ],
)
def test_an_unknown_on_busy_is_rejected_and_names_the_allowed_values(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="'wait' or 'fallback'"):
        PolicySpec.model_validate({"accounts": {"a": {"harness": "claude"}}, **bad})


# ------------------------------------------------------------------ wait


def test_wait_keeps_list_order_on_the_first_account_with_quota() -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": "order", "fallback": ["c"]})
    assert _router(spec).pick(REQ).account == "a"
    assert _waits_on(_router(spec, busy="a")) == ("a",)
    # only a blocked account gives way to the next one, and that one is waited for in turn
    assert _router(spec, blocked="a").pick(REQ).account == "b"
    assert _waits_on(_router(spec, busy="b", blocked="a")) == ("b",)


def test_a_wait_in_list_order_ends_on_the_slot_it_waited_for() -> None:
    router = _router(_policy({"accounts": ["a", "b"], "prefer": "order"}), busy="a")
    assert _waits_on(router) == ("a",)
    router.release("a")
    assert router.pick(REQ).account == "a"


@pytest.mark.parametrize("prefer", PEERS)
def test_wait_takes_any_free_peer_and_waits_for_all_before_the_fallback(prefer: str) -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": prefer, "fallback": ["c"]})
    assert _router(spec, busy="a").pick(REQ).account == "b"
    assert _waits_on(_router(spec, busy="ab")) == ("a", "b")
    # a blocked peer is not waited for while another one only lacks a slot
    assert _waits_on(_router(spec, busy="a", blocked="b")) == ("a",)


@pytest.mark.parametrize("prefer", ["order", *PEERS])
def test_wait_takes_the_fallback_once_every_account_is_blocked(prefer: str) -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": prefer, "fallback": ["c", "d"]})
    dec = _router(spec, blocked="ab").pick(REQ)
    assert dec.account == "c" and dec.fallback
    # a cooldown after a limit counts as the quota does
    router = _router(spec, blocked="a")
    router.report_limit("b")
    assert router.pick(REQ).account == "c"
    # the fallback accounts follow the same rule among themselves
    busy = _router(spec, busy="c", blocked="ab")
    if prefer == "order":
        assert _waits_on(busy) == ("c",)
    else:
        assert busy.pick(REQ).account == "d"


@pytest.mark.parametrize("on_busy", ["wait", "fallback"])
def test_a_slot_another_process_takes_first_counts_as_busy(on_busy: str, monkeypatch: pytest.MonkeyPatch) -> None:
    router = _router(_policy({"accounts": ["a", "b"], "prefer": "order"}, on_busy=on_busy))
    reserve = router._reserve

    def lost(name: str, holder: LockHolder | None) -> bool:
        return name != "a" and reserve(name, holder)

    monkeypatch.setattr(router, "_reserve", lost)
    if on_busy == "wait":
        assert _waits_on(router) == ("a",)
    else:
        assert router.pick(REQ).account == "b"


def test_an_opt_in_account_the_run_holds_back_is_not_waited_for() -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": "order"})
    spec.accounts["a"].opt_in = True
    assert _router(spec, busy="a").pick(REQ).account == "b"


def test_harness_restricts_the_accounts_and_keeps_on_busy() -> None:
    spec = _policy({"accounts": ["b", "a"], "prefer": "order"})
    assert _router(spec, busy="b").pick_with_override(REQ, "claude").busy
    assert _router(spec, busy="b", on_busy="fallback").pick_with_override(REQ, "claude").account == "a"


# ------------------------------------------------------------------ fallback


def test_fallback_goes_on_to_the_next_account_and_then_to_the_fallback_list() -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": "order", "fallback": ["c"], "on_busy": "fallback"})
    assert _router(spec, busy="a").pick(REQ).account == "b"
    dec = _router(spec, busy="ab").pick(REQ)
    assert dec.account == "c" and dec.fallback
    assert _router(spec, busy="a", blocked="b").pick(REQ).account == "c"
    assert _waits_on(_router(spec, busy="abc")) == ("a", "b", "c")


def test_an_after_branch_applies_its_own_on_busy() -> None:
    spec = _policy(
        {"accounts": ["a", "b"], "prefer": "order", "after": {"d": {"accounts": ["a", "b"], "on_busy": "fallback"}}}
    )
    router = _router(spec, busy="a")
    assert router.pick(REQ).busy
    assert router.pick(REQ.model_copy(update={"after_account": "d"})).account == "b"


# ------------------------------------------------------------------ --on-busy


def test_the_override_wins_over_the_policy_the_route_and_the_branch() -> None:
    route = {"accounts": ["a", "b"], "prefer": "order", "on_busy": "wait", "after": {"d": {"accounts": ["a"], "on_busy": "wait"}}}
    router = _router(_policy(route), busy="a", on_busy="fallback")
    assert {(r.on_busy, r.on_busy_from) for r in router.effective_routes()} == {("fallback", "--on-busy")}
    assert router.pick(REQ).account == "b"
    assert _waits_on(_router(_policy({**route, "on_busy": "fallback"}), busy="a", on_busy="wait")) == ("a",)


def test_a_route_override_keeps_the_on_busy_of_the_route() -> None:
    spec = _policy({"accounts": ["a"], "on_busy": "fallback"})
    override = RouteOverride.parse(spec, routes=["task:standard=c,b:order"])
    router = PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda harness: None, route_override=override)
    assert router.try_reserve("c")
    assert router.pick(REQ).account == "b"


def test_an_unknown_value_is_refused_and_a_known_one_described() -> None:
    spec = _policy(["a"])
    with pytest.raises(ValueError, match=r"--on-busy: unknown value 'queue' \(allowed: wait, fallback\)"):
        RouteOverride.parse(spec, on_busy="queue")
    assert RouteOverride.parse(spec, prefer="order", on_busy="fallback").describe() == "--prefer order --on-busy fallback"


def test_dop_plan_shows_on_busy_and_where_it_comes_from(tmp_path: Path) -> None:
    res = _plan(tmp_path)
    assert res.exit_code == 0, res.output
    assert "policy.on_busy: wait" in res.output and "wait (policy.on_busy)" in res.output
    res = _plan(tmp_path, "--on-busy", "fallback")
    assert res.exit_code == 0, res.output
    assert "Route override for this run: --on-busy fallback" in res.output
    assert "fallback (--on-busy)" in res.output
    res = _plan(tmp_path, "--on-busy", "queue")
    assert res.exit_code == 1 and "--on-busy: unknown value 'queue'" in res.output


def test_on_busy_needs_a_policy(tmp_path: Path) -> None:
    wf, _ = _files(tmp_path)
    res = CliRunner().invoke(app, ["plan", str(wf), "--on-busy", "wait", "--repo", str(tmp_path)])
    assert res.exit_code == 1
    assert "no policy is in effect" in " ".join(res.output.split())


@pytest.mark.parametrize("command", ["run", "resume"])
def test_run_and_resume_apply_on_busy_and_pass_it_to_a_detached_scheduler(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf, pol = _files(tmp_path)
    _board(tmp_path / "tasks.yaml", "T-1")
    argvs: list[list[str]] = []
    scheduled: list[dict[str, Any]] = []

    class FakeProc:
        pid = 1

        def poll(self) -> int:
            return 0

    def popen(argv: list[str], **_: Any) -> FakeProc:
        argvs.append(argv)
        return FakeProc()

    monkeypatch.setattr("dopflow.cli.subprocess.Popen", popen)
    monkeypatch.setattr("dopflow.cli._schedule", lambda **kw: scheduled.append(kw))
    args = [
        command, str(wf), "--policy", str(pol), "--on-busy", "fallback", "--tasks", str(tmp_path / "tasks.yaml"),
        "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"),
    ]
    for extra in ([], ["--detach"]):
        res = CliRunner().invoke(app, [*args, *extra])
        assert res.exit_code == 0, res.output
    assert [kw["on_busy"] for kw in scheduled] == ["fallback"]
    (argv,) = argvs
    assert argv[argv.index("--on-busy") + 1] == "fallback"


@pytest.mark.parametrize("on_busy", [None, "wait", "fallback"])
def test_run_started_journals_on_busy_only_when_it_is_given(on_busy: str | None, tmp_path: Path) -> None:
    spec = _route_policy()
    override = RouteOverride.parse(spec, prefer="order", on_busy=on_busy)
    engine, _ = _engine(tmp_path, _route_router(override, spec))
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    (started,) = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, RunStartedEvent)]
    assert started.route_override == override
    raw = json.loads(outcome.events_path.read_text(encoding="utf-8").splitlines()[0])
    # absent without the option, so an older dopflow reads the journal
    assert raw["route_override"].get("on_busy", "absent") == (on_busy or "absent")
