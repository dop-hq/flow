from pathlib import Path

import pytest

from dopflow.protocols import RateWindow, RouteRequest
from dopflow.routing import PolicyRouter, assign_experiment_arm
from dopflow.schema import ExperimentArmSpec, PolicySpec, RouteOverride, load_policy

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_deterministic_sha256_experiment_arm_and_weights() -> None:
    arms = {
        "a": ExperimentArmSpec(account="agy-gemini", weight=80),
        "b": ExperimentArmSpec(account="claude-sub", weight=20),
    }
    first = assign_experiment_arm("TASK-42", arms)
    assert first == assign_experiment_arm("TASK-42", arms)

    counts = {"a": 0, "b": 0}
    for i in range(500):
        counts[assign_experiment_arm(f"TASK-{i}", arms)] += 1
    assert 350 <= counts["a"] <= 450
    assert 50 <= counts["b"] <= 150


def test_router_spread_max_concurrent_quota_and_cooldown() -> None:
    now = 1_700_000_000.0
    pol = load_policy(EXAMPLES / "policy.yaml")
    router = PolicyRouter(pol, clock=lambda: now)

    # the repair route is [claude-sub (max 1), agy-gemini (max 2), agy-claude (max 1)], a list: it
    # takes policy.prefer, least-busy, so three parallel picks spread across all 3 accounts first.
    req = RouteRequest(kind="repair", task_id="TASK-10")
    d1 = router.pick(req)
    d2 = router.pick(req)
    d3 = router.pick(req)
    assert {d1.account, d2.account, d3.account} == {"agy-gemini", "claude-sub", "agy-claude"}

    # 4th pick lands on agy-gemini (max_concurrent=2)
    d4 = router.pick(req)
    assert d4.account == "agy-gemini"

    # 5th pick: all pools at max_concurrent -> busy
    d5 = router.pick(req)
    assert d5.busy is True

    # Release claude-sub -> available again
    router.release("claude-sub")
    d6 = router.pick(req)
    assert d6.account == "claude-sub"
    router.release("claude-sub")
    router.release("agy-gemini")
    router.release("agy-gemini")
    router.release("agy-claude")

    # Quota stop_at on agy-gemini (5h >= 0.90) blocks agy-gemini and fails over to claude-sub
    router.report_rate(
        "agy-gemini",
        RateWindow(status="allowed", five_hour_util=0.91, five_hour_resets_at=int(now + 600)),
    )
    d7 = router.pick(req)
    assert d7.account == "claude-sub"
    router.release("claude-sub")

    # Limit cooldown on claude-sub and agy-claude -> wait_seconds returned
    router.report_limit("claude-sub", resets_at=int(now + 300))
    router.report_limit("agy-claude", resets_at=int(now + 900))
    d8 = router.pick(req)
    assert d8.account is None
    assert d8.wait_seconds is not None
    assert d8.wait_seconds >= 420  # 300s + 120s reset margin


def test_experiment_on_limit_wait_vs_fallback() -> None:
    now = 1_700_000_000.0
    pol = load_policy(EXAMPLES / "policy.yaml")
    # Pick a task assigned to agy-solo
    task_id = next(
        f"TASK-{i}"
        for i in range(100)
        if assign_experiment_arm(f"TASK-{i}", pol.experiments["exp-agy-solo-vs-claude-seats"].arms)
        == "agy-solo"
    )
    router = PolicyRouter(pol, clock=lambda: now)
    req = RouteRequest(kind="task", tier="standard", task_id=task_id)

    dec = router.preview(req)
    assert dec.experiment == "exp-agy-solo-vs-claude-seats"
    assert dec.arm == "agy-solo"
    assert dec.account == "agy-gemini"

    # Block agy-gemini: on_limit=fallback falls back to claude-sub
    router.report_limit("agy-gemini", resets_at=int(now + 600))
    fallback = router.preview(req)
    assert fallback.account == "claude-sub"

    # Switch on_limit to "wait": stays on experiment and returns wait_seconds
    pol.experiments["exp-agy-solo-vs-claude-seats"].on_limit = "wait"
    waiting = router.preview(req)
    assert waiting.account is None
    assert waiting.arm == "agy-solo"
    assert waiting.wait_seconds is not None and waiting.wait_seconds > 0


def test_an_opt_in_account_runs_automatically_only_where_the_run_allows_its_harness(metered_adapter: None) -> None:
    pol = PolicySpec.model_validate(
        {
            "accounts": {
                "cl": {"harness": "claude", "max_concurrent": 1},
                "mt": {"harness": "metered", "opt_in": True, "models": {"task": "big"}},
            },
            "routes": {"task": ["cl", "mt"]},
        }
    )
    req = RouteRequest(kind="task", tier="standard", task_id="TASK-1")

    router = PolicyRouter(pol)
    assert router.candidates_for(req) == ["cl"]
    assert router.pick(req).account == "cl"
    held = router.pick(req)  # cl is full; the route's opt_in account stays out
    assert held.account is None and held.busy and "max_concurrent: cl" in held.reason

    # `--harness metered` runs it without --allow-harness
    explicit = PolicyRouter(pol).pick_with_override(req, "metered")
    assert (explicit.harness, explicit.account) == ("metered", "mt")

    router.release("cl")  # the slot of the machine is free for the next router

    # `--allow-harness metered` puts it in its place in the route
    allowed = PolicyRouter(pol, route_override=RouteOverride.parse(pol, allow_harnesses=["metered"]))
    assert allowed.candidates_for(req) == ["cl", "mt"]
    assert allowed.pick(req).account == "cl"
    assert allowed.pick(req).account == "mt"


def test_a_route_of_held_back_opt_in_accounts_refuses_with_the_option_that_allows_them(metered_adapter: None) -> None:
    pol = PolicySpec.model_validate(
        {"accounts": {"cl": {"harness": "claude"}, "mt": {"harness": "metered", "opt_in": True}}, "routes": {"task": ["mt"]}}
    )
    req = RouteRequest(kind="task", tier="standard")
    refused = PolicyRouter(pol).pick(req)
    assert refused.refused and refused.account is None
    assert refused.reason == (
        "the route 'task' has only opt_in accounts (mt), and the run allows none of their harnesses: "
        "--allow-harness metered"
    )
    allowed = PolicyRouter(pol, route_override=RouteOverride.parse(pol, allow_harnesses=["metered"]))
    assert allowed.pick(req).account == "mt"


def test_an_opt_in_account_stays_out_of_a_kind_the_policy_does_not_route(metered_adapter: None) -> None:
    pol = PolicySpec.model_validate(
        {"accounts": {"cl": {"harness": "claude"}, "mt": {"harness": "metered", "opt_in": True}}}
    )
    req = RouteRequest(kind="repair")
    assert PolicyRouter(pol).candidates_for(req) == ["cl"]
    allowed = PolicyRouter(pol, route_override=RouteOverride.parse(pol, allow_harnesses=["metered"]))
    assert allowed.candidates_for(req) == ["cl", "mt"]


def _claude_policy() -> PolicySpec:
    return PolicySpec.model_validate(
        {
            "accounts": {"claude-sub": {"harness": "claude", "models": {"task": "opus"}}},
            "routes": {
                "task:mechanical": ["claude-sub"],
                "task:standard": ["claude-sub"],
                "task:reasoning": ["claude-sub"],
                "review": ["claude-sub"],
            },
        }
    )


def test_claude_route_derives_no_effort_from_the_task_tier() -> None:
    router = PolicyRouter(_claude_policy(), clock=lambda: 1_700_000_000.0)
    for tier in ("mechanical", "standard", "reasoning"):
        dec = router.preview(RouteRequest(kind="task", tier=tier, task_id="TASK-1"))
        assert (dec.harness, dec.model, dec.effort) == ("claude", "opus", None)


def test_claude_route_takes_the_effort_from_the_model_name() -> None:
    router = PolicyRouter(_claude_policy(), clock=lambda: 1_700_000_000.0)
    for suffix in ("low", "medium", "high", "xhigh", "max"):
        req = RouteRequest(kind="task", tier="mechanical", task_id="TASK-1", model_override=f"claude-opus-5-5-{suffix}")
        dec = router.preview(req)
        assert (dec.model, dec.effort) == ("claude-opus-5-5", suffix)


def test_claude_route_without_suffix_passes_a_requested_effort() -> None:
    router = PolicyRouter(_claude_policy(), clock=lambda: 1_700_000_000.0)
    assert router.preview(RouteRequest(kind="review", task_id="TASK-1")).effort is None
    override = RouteRequest(kind="task", tier="mechanical", task_id="TASK-1", effort_override="xhigh")
    assert router.preview(override).effort == "xhigh"


NOW = 1_700_000_000


def _fallback_router(*, max_concurrent: int | None = None) -> PolicyRouter:
    """Route `task` of the account `main` with the fallback `spare`, on a standing clock."""
    account: dict[str, object] = {"harness": "claude", "models": {"task": "opus"}}
    if max_concurrent is not None:
        account["max_concurrent"] = max_concurrent
    policy = PolicySpec.model_validate(
        {
            "accounts": {"main": account, "spare": account},
            "routes": {"task": {"accounts": ["main"], "fallback": ["spare"]}},
        }
    )
    return PolicyRouter(policy, clock=lambda: float(NOW))


def test_a_later_shorter_limit_does_not_shorten_a_running_block() -> None:
    router = _fallback_router()
    router.report_limit("main", resets_at=NOW + 3600)
    router.report_limit("main", resets_at=NOW + 60)
    assert router.block_of("main")[:2] == (True, 3600 + 120)


def test_a_limit_whose_reset_time_has_passed_still_blocks() -> None:
    router = _fallback_router()
    router.report_limit("main", resets_at=NOW - 3600)
    assert router.block_of("main")[:2] == (True, 900)


@pytest.mark.parametrize(("five_hour_in", "seven_day_in"), [(7200, 600), (600, 7200)])
def test_of_two_windows_over_the_threshold_the_later_reset_counts(five_hour_in: int, seven_day_in: int) -> None:
    router = _fallback_router()
    router.report_rate(
        "main",
        RateWindow(
            five_hour_util=1.0,
            five_hour_resets_at=NOW + five_hour_in,
            seven_day_util=1.0,
            seven_day_resets_at=NOW + seven_day_in,
        ),
    )
    assert router.block_of("main")[:2] == (True, 7200 + 120)


@pytest.mark.parametrize(("five_hour_in", "seven_day_in"), [(7200, 600), (600, 7200)])
def test_a_refused_window_waits_for_the_latest_reset(five_hour_in: int, seven_day_in: int) -> None:
    router = _fallback_router()
    router.report_rate(
        "main",
        RateWindow(
            status="rejected",
            five_hour_resets_at=NOW + five_hour_in,
            seven_day_resets_at=NOW + seven_day_in,
        ),
    )
    assert router.block_of("main") == (True, 7200 + 120, "quota rejected")


@pytest.mark.parametrize(
    ("main_in", "spare_in", "waits_for"),
    [(3600, 600, "spare"), (600, 3600, "main")],
)
def test_two_blocked_routes_wait_for_the_one_that_frees_first(main_in: int, spare_in: int, waits_for: str) -> None:
    router = _fallback_router()
    router.report_limit("main", resets_at=NOW + main_in)
    router.report_limit("spare", resets_at=NOW + spare_in)
    decision = router.pick(RouteRequest(kind="task", task_id="TASK-1"))
    assert (decision.wait_account, decision.wait_seconds) == (waits_for, 600 + 120)


def test_a_blocked_main_route_with_a_full_fallback_waits_for_the_fallback_slot() -> None:
    router = _fallback_router(max_concurrent=1)
    router.report_limit("main", resets_at=NOW + 3600)
    assert router.try_reserve("spare")
    decision = router.pick(RouteRequest(kind="task", task_id="TASK-1"))
    assert (decision.busy, decision.wait_seconds) == (True, None)
    assert decision.reason == "accounts at max_concurrent: spare"


@pytest.mark.parametrize("spare_state", ["blocked", "full"])
def test_a_full_main_route_waits_for_its_own_slot(spare_state: str) -> None:
    router = _fallback_router(max_concurrent=1)
    assert router.try_reserve("main")
    if spare_state == "blocked":
        router.report_limit("spare", resets_at=NOW + 600)
    else:
        assert router.try_reserve("spare")
    decision = router.pick(RouteRequest(kind="task", task_id="TASK-1"))
    assert (decision.busy, decision.wait_seconds) == (True, None)
    assert decision.reason == "accounts at max_concurrent: main"
