"""A route chooses among its free accounts by a preference: list order, least busy, least or most
quota headroom. The preference applies to the first choice of an account for a session; a resumed
session keeps its account."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from test_engine_and_cli import FakeHarness
from test_limit_retry import Clock
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent, SessionBoundEvent
from dopflow.protocols import EventCallback, RateWindow, RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter, headroom_of
from dopflow.schema import PolicySpec, load_policy
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]
NOW = 1_700_000_000.0


def _policy(route: Any, *, accounts: dict[str, dict[str, Any]] | None = None, **options: Any) -> PolicySpec:
    accounts = accounts or {name: {"harness": "claude", "stop_at": {"five_hour": 0.95, "seven_day": 0.95}} for name in "abc"}
    return PolicySpec.model_validate(
        {"accounts": accounts, "routes": {"task:standard": route}, "policy": options}
    )


def _router(spec: PolicySpec, **rates: RateWindow) -> PolicyRouter:
    """A router whose accounts have the given windows reported and no live reads."""
    router = PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda harness: None)
    for account, window in rates.items():
        router.report_rate(account, window)
    return router


def _used(five: float | None, seven: float | None = None) -> RateWindow:
    return RateWindow(status="allowed", five_hour_util=five, seven_day_util=seven)


REQ = RouteRequest(kind="task", tier="standard", task_id="TASK-1")


# ------------------------------------------------------------------ the policy


def test_a_route_is_a_list_or_a_mapping_of_accounts_and_prefer() -> None:
    spec = PolicySpec.model_validate(
        {
            "accounts": {"a": {"harness": "claude"}, "b": {"harness": "claude"}},
            "routes": {
                "task:mechanical": {"accounts": ["a", "b"], "prefer": "least-headroom"},
                "review": ["b", "a"],
                "security-review": {"accounts": ["a"]},
                "custom-key": {"accounts": ["b"], "prefer": "order"},
            },
            "policy": {"prefer": "most-headroom"},
        }
    )
    assert spec.routes["task:mechanical"].accounts == ["a", "b"]
    assert spec.routes["task:mechanical"].prefer == "least-headroom"
    assert spec.routes["review"].accounts == ["b", "a"] and spec.routes["review"].prefer is None
    router = _router(spec)
    assert router.route_for(RouteRequest(kind="task", tier="mechanical")) == (["a", "b"], "least-headroom")
    assert router.route_for(RouteRequest(kind="review")) == (["b", "a"], "most-headroom")
    assert router.route_for(RouteRequest(kind="custom-key")) == (["b"], "order")
    # no route: every account, in declaration order, with the policy's preference
    assert router.route_for(RouteRequest(kind="repair")) == (["a", "b"], "most-headroom")


def test_an_unknown_prefer_is_rejected_and_names_the_allowed_values() -> None:
    accounts = {"a": {"harness": "claude"}}
    for bad in (
        {"routes": {"review": {"accounts": ["a"], "prefer": "cheapest"}}},
        {"policy": {"prefer": "cheapest"}},
    ):
        with pytest.raises(ValidationError) as exc:
            PolicySpec.model_validate({"accounts": accounts, **bad})
        text = str(exc.value)
        for allowed in ("order", "least-busy", "least-headroom", "most-headroom"):
            assert allowed in text
    with pytest.raises(ValidationError, match="Extra inputs"):
        PolicySpec.model_validate({"accounts": accounts, "routes": {"review": {"accounts": ["a"], "prefers": "order"}}})
    with pytest.raises(ValidationError, match="unknown account 'x'"):
        PolicySpec.model_validate({"accounts": accounts, "routes": {"review": {"accounts": ["x"]}}})


def test_dop_validate_rejects_an_unknown_prefer(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\nmodules:\n  hello:\n    type: exec\n    cmd: echo\n"
        "flows:\n  build:\n    - use: hello\n",
        encoding="utf-8",
    )
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        "accounts:\n  a: {harness: claude}\nroutes:\n  review: {accounts: [a], prefer: cheapest}\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "400"})
    assert res.exit_code == 1
    assert "policy invalid" in res.output
    for allowed in ("order", "least-busy", "least-headroom", "most-headroom"):
        assert allowed in res.output
    pol.write_text(
        "accounts:\n  a: {harness: claude}\nroutes:\n  review: {accounts: [a], prefer: most-headroom}\n"
        "policy: {prefer: order}\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "400"})
    assert res.exit_code == 0, res.output


def test_policy_prefer_defaults_to_least_busy() -> None:
    assert _policy(["a"]).policy.prefer == "least-busy"


@pytest.mark.parametrize(("old", "new"), [(True, "least-busy"), (False, "order")])
def test_spread_across_subscriptions_reads_as_prefer_with_a_warning(old: bool, new: str, tmp_path: Path) -> None:
    spec = _policy(["a"], spread_across_subscriptions=old)
    assert spec.policy.prefer == new
    assert spec.deprecated_terms == [
        (f"spread_across_subscriptions: {str(old).lower()}", f"prefer: {new}", "policy: of policy.yaml")
    ]
    assert "spread_across_subscriptions" not in spec.model_dump(mode="json")["policy"]

    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "version: 1\nname: t\nentry: build\nmodules:\n  hello:\n    type: exec\n    cmd: echo\n"
        "flows:\n  build:\n    - use: hello\n",
        encoding="utf-8",
    )
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        f"accounts:\n  a: {{harness: claude}}\npolicy:\n  spread_across_subscriptions: {str(old).lower()}\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf), "--policy", str(pol)], env={"COLUMNS": "400"})
    assert res.exit_code == 0, res.output
    assert f"spread_across_subscriptions: {str(old).lower()} is deprecated, use prefer: {new}" in res.output


def test_a_policy_with_both_prefer_and_spread_across_subscriptions_is_rejected() -> None:
    with pytest.raises(ValidationError, match="both prefer: and spread_across_subscriptions:"):
        _policy(["a"], prefer="order", spread_across_subscriptions=True)


def test_the_example_policy_uses_prefer() -> None:
    raw = yaml.safe_load((REPO / "examples/policy.yaml").read_text(encoding="utf-8"))
    assert "spread_across_subscriptions" not in raw["policy"] and raw["policy"]["prefer"] == "least-busy"
    spec = load_policy(REPO / "examples/policy.yaml")
    assert spec.deprecated_terms == []
    assert spec.routes["task:mechanical"].prefer == "least-headroom"
    assert spec.routes["review:standard"].prefer == "most-headroom"
    assert spec.routes["repair"].prefer is None


# ------------------------------------------------------------------ the router


def test_headroom_is_the_smallest_threshold_minus_utilization_over_the_known_windows() -> None:
    spec = _policy(["a"], accounts={"a": {"harness": "claude", "stop_at": {"five_hour": 0.9, "seven_day": 0.8}}})
    account = spec.accounts["a"]
    assert headroom_of(None, account, NOW) is None
    assert headroom_of(_used(None, None), account, NOW) is None
    assert headroom_of(_used(0.5, None), account, NOW) == pytest.approx(0.4)
    assert headroom_of(_used(None, 0.5), account, NOW) == pytest.approx(0.3)
    assert headroom_of(_used(0.5, 0.7), account, NOW) == pytest.approx(0.1)
    # a window whose reset has passed counts as unused
    stale = RateWindow(five_hour_util=0.89, five_hour_resets_at=int(NOW) - 5, seven_day_util=0.1)
    assert headroom_of(stale, account, NOW) == pytest.approx(0.7)


def test_least_headroom_takes_the_free_account_with_the_smallest_headroom() -> None:
    spec = _policy({"accounts": ["a", "b", "c"], "prefer": "least-headroom"})
    router = _router(spec, a=_used(0.2), b=_used(0.8), c=_used(0.5))
    assert router.pick(REQ).account == "b"


def test_most_headroom_takes_the_free_account_with_the_largest_headroom() -> None:
    spec = _policy({"accounts": ["a", "b", "c"], "prefer": "most-headroom"})
    router = _router(spec, a=_used(0.2), b=_used(0.8), c=_used(0.1))
    assert router.pick(REQ).account == "c"


def test_headroom_takes_the_smaller_of_the_two_windows() -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": "most-headroom"})
    # a: 5h nearly free but 7d at 90 % -> 0.05 headroom; b: 0.3
    router = _router(spec, a=_used(0.1, 0.9), b=_used(0.65, 0.5))
    assert router.pick(REQ).account == "b"


def test_an_unknown_utilization_counts_as_full_headroom_under_most_and_none_under_least() -> None:
    most = _router(_policy({"accounts": ["a", "b", "c"], "prefer": "most-headroom"}), b=_used(0.0), c=_used(0.5))
    # `a` reads no window: full headroom; `b` is unused: the same, so the list order decides
    assert most.pick(REQ).account == "a"
    most = _router(_policy({"accounts": ["b", "a", "c"], "prefer": "most-headroom"}), b=_used(0.3), c=_used(0.5))
    assert most.pick(REQ).account == "a"

    least = _router(_policy({"accounts": ["b", "c", "a"], "prefer": "least-headroom"}), b=_used(0.3), c=_used(0.5))
    assert least.pick(REQ).account == "a"
    # a window with neither utilization known is unknown as well
    least = _router(
        _policy({"accounts": ["b", "c", "a"], "prefer": "least-headroom"}), b=_used(0.3), c=_used(0.5), a=_used(None)
    )
    assert least.pick(REQ).account == "a"


def test_headroom_ties_go_by_list_order() -> None:
    for prefer in ("least-headroom", "most-headroom"):
        spec = _policy({"accounts": ["c", "a", "b"], "prefer": prefer})
        router = _router(spec, a=_used(0.4), b=_used(0.4), c=_used(0.4))
        assert router.pick(REQ).account == "c"


def test_the_preference_orders_only_free_accounts() -> None:
    spec = _policy(
        {"accounts": ["a", "b", "c"], "prefer": "least-headroom"},
        accounts={
            "a": {"harness": "claude", "stop_at": {"five_hour": 0.95, "seven_day": 0.95}},
            "b": {"harness": "claude", "max_concurrent": 1, "stop_at": {"five_hour": 0.95, "seven_day": 0.95}},
            "c": {"harness": "claude", "stop_at": {"five_hour": 0.95, "seven_day": 0.95}},
        },
    )
    # a is blocked (96 % >= 95 %), b is the tightest free account but full, so c is picked
    router = _router(spec, a=RateWindow(five_hour_util=0.96, five_hour_resets_at=int(NOW) + 600), b=_used(0.9), c=_used(0.3))
    assert router.pick(REQ).account == "b"
    assert router.pick(REQ).account == "c"
    assert router.pick(REQ).account == "c"


def test_order_takes_the_first_free_account_and_least_busy_the_fewest_sessions() -> None:
    order = _router(_policy({"accounts": ["a", "b"], "prefer": "order"}))
    assert [order.pick(REQ).account for _ in range(3)] == ["a", "a", "a"]
    busy = _router(_policy({"accounts": ["a", "b"], "prefer": "least-busy"}))
    assert [busy.pick(REQ).account for _ in range(4)] == ["a", "b", "a", "b"]


def test_policy_prefer_applies_to_a_list_route_and_a_route_prefer_overrides_it() -> None:
    listed = _router(_policy(["a", "b"], prefer="order"))
    assert [listed.pick(REQ).account for _ in range(2)] == ["a", "a"]
    own = _router(_policy({"accounts": ["a", "b"], "prefer": "least-busy"}, prefer="order"))
    assert [own.pick(REQ).account for _ in range(2)] == ["a", "b"]
    assert own.pick(REQ).prefer == "least-busy" and listed.pick(REQ).prefer == "order"


def test_the_preference_applies_to_a_route_whatever_its_key() -> None:
    spec = PolicySpec.model_validate(
        {
            "accounts": {n: {"harness": "claude"} for n in "ab"},
            "routes": {"security-review": {"accounts": ["a", "b"], "prefer": "most-headroom"}},
        }
    )
    router = _router(spec, a=_used(0.8), b=_used(0.1))
    assert router.pick(RouteRequest(kind="security-review", task_id="T")).account == "b"


def test_the_explicit_harness_override_chooses_by_the_routes_preference() -> None:
    spec = _policy({"accounts": ["a", "b"], "prefer": "most-headroom"})
    router = _router(spec, a=_used(0.8), b=_used(0.1), c=_used(0.5))
    assert router.pick_with_override(REQ, "claude").account == "b"


def test_the_wave_9_case_picks_the_claude_account_with_an_unknown_window_under_most_headroom() -> None:
    """claude-sub runs 1 of 2 sessions and reads no window (read_usage returned None); agy-gemini
    is idle at 93 % of 95 %; claude-sub comes first in the review route."""

    class Adapter:
        def read_usage(self, bucket: str | None = None) -> RateWindow | None:
            return None if bucket == "claude" else RateWindow(status="allowed", five_hour_util=0.93)

    spec = PolicySpec.model_validate(
        {
            "accounts": {
                "claude-sub": {"harness": "claude", "quota_bucket": "claude", "max_concurrent": 2},
                "agy-gemini": {
                    "harness": "agy",
                    "quota_bucket": "gemini",
                    "stop_at": {"five_hour": 0.95, "seven_day": 0.95},
                },
            },
            "routes": {"review": {"accounts": ["claude-sub", "agy-gemini"], "prefer": "most-headroom"}},
        }
    )
    review = RouteRequest(kind="review", task_id="TASK-94")
    router = PolicyRouter(spec, clock=lambda: NOW, adapter_of=lambda harness: Adapter())  # type: ignore[arg-type,return-value]
    assert router.try_reserve("claude-sub")
    dec = router.pick(review)
    assert dec.account == "claude-sub" and dec.prefer == "most-headroom"
    # the default preference would have taken the idle account
    spec.routes["review"].prefer = "least-busy"
    assert router.pick(review).account == "agy-gemini"


# ------------------------------------------------------------------ journal, plan, sessions


def _wf() -> Any:
    from dopflow.schema import WorkflowSpec

    return WorkflowSpec.model_validate(
        {
            "name": "prefer",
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


def _two_routes() -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {n: {"harness": "claude", "stop_at": {"five_hour": 0.95, "seven_day": 0.95}} for n in ("acct-a", "acct-b")},
            "routes": {
                "task:standard": {"accounts": ["acct-a", "acct-b"], "prefer": "order"},
                "review": {"accounts": ["acct-a", "acct-b"], "prefer": "most-headroom"},
            },
        }
    )


def test_node_started_journals_the_preference_that_chose_the_account(tmp_path: Path) -> None:
    router = _router(_two_routes(), **{"acct-a": _used(0.9)})
    engine, _ = _engine(tmp_path, router)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    started = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    assert [(e.step_id, e.account, e.prefer) for e in started] == [
        ("impl", "acct-a", "order"),
        ("review", "acct-b", "most-headroom"),
    ]


def test_a_started_unit_keeps_its_account_on_resume_and_a_fresh_session_chooses_by_preference(
    tmp_path: Path,
) -> None:
    # impl ran on acct-b before the run stopped; its route says `order`, which would take acct-a
    journal = EventJournal(tmp_path / "runs" / "20261211-1000-aaaa")
    journal.append(RunStartedEvent(run_id="20261211-1000-aaaa", workflow="prefer", entry="build", only_task="TASK-1"))
    journal.append(
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", module="impl", node_type="agent", task_id="TASK-1",
            account="acct-b", harness="claude", model="opus", prefer="order",
        )
    )
    journal.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-1", session_id="sess-1"))

    # acct-b has the smaller headroom, acct-a an unknown window: a fresh review prefers acct-a
    router = _router(_two_routes(), **{"acct-b": _used(0.5)})
    engine, requests = _engine(tmp_path, router)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.resumed is True and outcome.ok, outcome.error
    started = [e for e in EventJournal(outcome.events_path.parent).read_events() if isinstance(e, NodeStartedEvent)]
    resumed, review = started[-2], started[-1]
    assert (resumed.step_id, resumed.account, resumed.switch_mode) == ("impl", "acct-b", "continue")
    assert resumed.prefer == "order"  # the preference that first chose acct-b, not the route's current one
    assert requests[0].resume_session_id == "sess-1"
    assert (review.step_id, review.account, review.prefer) == ("review", "acct-a", "most-headroom")
    assert requests[1].resume_session_id is None


# ------------------------------------------------------------------ dop plan


def test_dop_plan_shows_each_routes_preference(tmp_path: Path) -> None:
    wf = tmp_path / "wf.yaml"
    wf.write_text(json.dumps(_wf().model_dump(mode="json")), encoding="utf-8")
    pol = tmp_path / "policy.yaml"
    pol.write_text(json.dumps(_two_routes().model_dump(mode="json")), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        ["plan", str(wf), "--policy", str(pol), "--only", "TASK-7", "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert "policy.prefer: least-busy" in res.output
    rows = {line.split("│")[1].strip(): line for line in res.output.splitlines() if line.startswith(("│ review", "│ task:standard"))}
    assert "most-headroom" in rows["review"] and "order" in rows["task:standard"]
    assert "by order" in res.output and "by most-headroom" in res.output
