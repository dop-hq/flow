"""An account declares its models per route kind and tier; the router reads `models[kind][tier]`,
`dop validate` names the gaps, and a tier no route covers fails its node (ADR-0001 P2, P5)."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine.plan import build_plan
from dopflow.protocols import RouteRequest, Task
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_policy, load_workflow

REPO = Path(__file__).resolve().parents[1]
ENV = {"COLUMNS": "300"}
NOW = 1_700_000_000.0


def _policy(models: dict[str, Any], routes: dict[str, Any] | None = None, **extra: Any) -> PolicySpec:
    return PolicySpec.model_validate(
        {"accounts": {"a": {"harness": "claude", "models": models}}, "routes": routes or {}, **extra}
    )


TIERED = {
    "task": {"mechanical": "m1", "standard": "m2", "reasoning": "m3"},
    "review": {"mechanical": "r1", "standard": "r2", "reasoning": "r3"},
}


def test_router_reads_the_model_of_the_kind_and_tier() -> None:
    router = PolicyRouter(_policy(TIERED), clock=lambda: NOW)
    for kind, tier, model in [
        ("task", "mechanical", "m1"),
        ("task", "reasoning", "m3"),
        ("review", "standard", "r2"),
        ("review", "reasoning", "r3"),
    ]:
        dec = router.preview(RouteRequest(kind=kind, tier=tier, task_id="T"))
        assert dec.model == model


def test_a_model_map_has_no_fallback_between_kinds_or_tiers() -> None:
    models = {"task": {"standard": "m2"}, "session": {"standard": "s"}, "standard": {"standard": "x"}}
    router = PolicyRouter(_policy(models), clock=lambda: NOW)
    spec = router.spec.accounts["a"]
    assert spec.model_of("task", "standard") == "m2"
    assert spec.model_of("task", "reasoning") is None  # no fall back to 'standard'
    assert spec.model_of("review", "standard") is None  # no fall back to another kind
    assert spec.model_of("review", None) is None
    # a missing model runs on the adapter's own default model
    dec = router.preview(RouteRequest(kind="review", tier="standard", task_id="T"))
    assert dec.model == "opus"


def test_a_kind_with_one_model_names_it_for_every_tier_and_for_none() -> None:
    router = PolicyRouter(_policy({"repair": "claude-opus-5-5-medium"}), clock=lambda: NOW)
    for tier in (None, "reasoning"):
        assert router.preview(RouteRequest(kind="repair", tier=tier, task_id="T")).model == "claude-opus-5-5"


def test_the_old_flat_model_map_is_refused() -> None:
    with pytest.raises(ValidationError, match="route kind"):
        _policy({"standard": "opus", "review": "opus"}, {"task:standard": ["a"]})


def test_seats_and_agent_models_are_gone() -> None:
    from dopflow.schema import AccountSpec

    assert "seats" not in AccountSpec.model_fields
    assert "agent_models" not in AccountSpec.model_fields


# ------------------------------------------------------------------ tiers are opaque to the core


def test_tiers_are_the_route_and_model_keys_and_none_is_standard() -> None:
    policy = _policy(
        {"task": {"quick": "m1", "deep": "m3"}},
        {"task:quick": ["a"], "task:deep": ["a"], "review": ["a"]},
    )
    assert policy.tiers() == {"quick", "deep"}
    router = PolicyRouter(policy, clock=lambda: NOW)
    assert router.preview(RouteRequest(kind="task", tier="deep", task_id="T")).account == "a"
    refused = router.preview(RouteRequest(kind="task", tier="standard", task_id="T"))
    assert refused.account is None and refused.refused
    assert "standard" in (refused.reason or "") and "task" in (refused.reason or "")


def test_a_task_without_tier_uses_the_task_route_only_when_declared() -> None:
    tiered = _policy({"task": {"standard": "m"}}, {"task:standard": ["a"]})
    dec = PolicyRouter(tiered, clock=lambda: NOW).preview(RouteRequest(kind="task", task_id="T"))
    assert dec.refused and dec.account is None  # no fall back to task:standard

    plain = _policy({"task": "m"}, {"task": ["a"], "task:standard": ["a"]})
    dec = PolicyRouter(plain, clock=lambda: NOW).preview(RouteRequest(kind="task", task_id="T"))
    assert dec.account == "a" and not dec.refused


def test_a_kind_route_covers_every_tier_of_its_kind() -> None:
    policy = _policy(TIERED, {"review": ["a"], "task:standard": ["a"]})
    router = PolicyRouter(policy, clock=lambda: NOW)
    assert router.preview(RouteRequest(kind="review", tier="reasoning", task_id="T")).account == "a"


def test_a_kind_without_any_route_takes_every_account() -> None:
    router = PolicyRouter(_policy(TIERED, {"task:standard": ["a"]}), clock=lambda: NOW)
    assert router.preview(RouteRequest(kind="repair", task_id="T")).account == "a"


# ------------------------------------------------------------------ dop validate


def _workflow(tmp_path: Path, requires: dict[str, str]) -> Path:
    modules: dict[str, Any] = {
        name: {"type": "agent", "requires": req, "prompt": "do it"} for name, req in requires.items()
    }
    steps = [{"use": name} for name in requires]
    path = tmp_path / "workflow.yaml"
    path.write_text(
        yaml.safe_dump({"name": "t", "entry": "main", "modules": modules, "flows": {"main": steps}}),
        encoding="utf-8",
    )
    return path


def _policy_file(tmp_path: Path, accounts: dict[str, Any], routes: dict[str, Any]) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump({"accounts": accounts, "routes": routes}), encoding="utf-8")
    return path


def _validate(wf: Path, policy: Path) -> Any:
    return CliRunner().invoke(app, ["validate", str(wf), "--policy", str(policy)], env=ENV)


def test_validate_names_every_route_account_lacking_a_model(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})", "rev": "llm(review:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {
            "full": {"harness": "claude", "models": TIERED},
            "no-review": {"harness": "claude", "models": {"task": TIERED["task"]}},
            "no-reasoning": {
                "harness": "claude",
                "models": {"task": TIERED["task"], "review": {"mechanical": "r", "standard": "r"}},
            },
        },
        {
            "task:mechanical": ["full", "no-review", "no-reasoning"],
            "task:standard": ["full", "no-review", "no-reasoning"],
            "task:reasoning": ["full", "no-review", "no-reasoning"],
            "review": ["full", "no-review", "no-reasoning"],
        },
    )
    result = _validate(wf, pol)
    assert result.exit_code == 1
    out = " ".join(result.output.split())
    assert "no-review" in out and "review" in out
    assert "no-reasoning" in out and "reasoning" in out
    assert "account 'full'" not in out


def test_validate_passes_when_every_route_account_has_its_models(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})", "rev": "llm(review:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {"full": {"harness": "claude", "models": TIERED}},
        {"task:mechanical": ["full"], "task:standard": ["full"], "task:reasoning": ["full"], "review": ["full"]},
    )
    result = _validate(wf, pol)
    assert result.exit_code == 0, result.output


def test_validate_checks_a_fixed_tier_and_a_tierless_kind(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"probe": "llm(task:mechanical)", "fix": "llm(repair)"})
    pol = _policy_file(
        tmp_path,
        {"x": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task:mechanical": ["x"], "repair": ["x"]},
    )
    result = _validate(wf, pol)
    assert result.exit_code == 1
    out = " ".join(result.output.split())
    assert "'x'" in out and "task" in out and "mechanical" in out and "repair" in out


def test_validate_names_an_account_lacking_a_model_for_a_task_without_tier(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {"a": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task": ["a"], "task:standard": ["a"]},
    )
    out = " ".join(_validate(wf, pol).output.split())
    assert "warning" in out and "without tier" in out and "'a'" in out


def test_validate_keeps_the_error_of_a_node_requesting_no_tier_next_to_a_task_tier_node(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"fix": "llm(task)", "impl": "llm(task:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {"a": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task": ["a"], "task:standard": ["a"]},
    )
    result = _validate(wf, pol)
    assert result.exit_code == 1
    out = " ".join(result.output.split())
    assert "policy invalid" in out and "'a'" in out and "models.task" in out and "requested by fix)" in out


def test_validate_checks_a_task_without_tier_when_the_policy_names_no_tier(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})"})
    pol = _policy_file(tmp_path, {"a": {"harness": "claude"}}, {"task": ["a"]})
    result = _validate(wf, pol)
    assert result.exit_code == 0  # which tier a task has is data, so the gap is a warning
    out = " ".join(result.output.split())
    assert "'a'" in out and "without tier" in out


def test_validate_does_not_check_a_task_without_tier_when_no_kind_route_exists(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {"a": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task:standard": ["a"]},
    )
    assert _validate(wf, pol).exit_code == 0


def test_validate_warns_when_a_kind_without_route_has_no_model_on_any_account(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:standard)", "rev": "llm(review:standard)"})
    pol = _policy_file(
        tmp_path,
        {"a": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task:standard": ["a"]},
    )
    result = _validate(wf, pol)
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "kind 'review'" in out and "default model" in out


def test_validate_names_a_tier_no_route_covers(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {"impl": "llm(task:{{task.tier}})"})
    pol = _policy_file(
        tmp_path,
        {"x": {"harness": "claude", "models": {"task": {"standard": "m", "reasoning": "h"}}}},
        {"task:standard": ["x"]},
    )
    result = _validate(wf, pol)
    assert result.exit_code == 1
    assert "reasoning" in result.output


def test_the_shipped_policy_and_workflows_validate() -> None:
    policy = REPO / "examples" / "policy.yaml"
    for flow in (REPO / "dopflow.yaml", REPO / "examples" / "build.yaml"):
        result = _validate(flow, policy)
        assert result.exit_code == 0, f"{flow}: {result.output}"


def test_the_shipped_policy_declares_models_by_kind_and_tier() -> None:
    policy = load_policy(REPO / "examples" / "policy.yaml")
    assert policy.tiers() == {"mechanical", "standard", "reasoning"}
    for account in policy.accounts.values():
        assert isinstance(account.models.get("task"), dict)


def test_the_repo_workflow_asks_for_the_task_tier_on_review_nodes() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    unit_reviews = [wf.modules["review"], wf.modules["security-review"]]
    assert all(m.requires == "llm(review:{{task.tier}})" for m in unit_reviews)
    # land-flow reviews run on both unit lanes and the wave lane, so they request a fixed tier
    land_reviews = [wf.modules["resolve-review"], wf.modules["repair-review"], wf.modules["lane-repair-review"]]
    assert all(m.requires == "llm(review:standard)" for m in land_reviews)


# ------------------------------------------------------------------ dop plan


def _plan_workflow() -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "name": "t",
            "entry": "main",
            "modules": {"impl": {"type": "agent", "requires": "llm(task:{{task.tier}})", "prompt": "x"}},
            "flows": {"main": [{"use": "impl"}]},
        }
    )


def _task(tier: str | None) -> Task:
    return Task(id="TASK-1", title="t", tier=tier)


def test_plan_names_a_task_whose_tier_no_route_covers() -> None:
    policy = _policy({"task": {"standard": "m"}}, {"task:standard": ["a"]})
    report = build_plan(_plan_workflow(), router=PolicyRouter(policy, clock=lambda: NOW), task=_task("reasoning"))
    assert len(report.problems) == 1
    assert "TASK-1" in report.problems[0] and "reasoning" in report.problems[0]

    ok = build_plan(_plan_workflow(), router=PolicyRouter(policy, clock=lambda: NOW), task=_task("standard"))
    assert ok.problems == []
    assert ok.steps[0].account == "a"


def test_plan_without_a_task_names_a_node_no_route_covers() -> None:
    policy = _policy({"task": {"standard": "m"}}, {"task:standard": ["a"]})
    report = build_plan(_plan_workflow(), router=PolicyRouter(policy, clock=lambda: NOW))
    assert len(report.problems) == 1
    assert report.problems[0].startswith("node main/impl cannot be routed") and "no tier" in report.problems[0]


def test_plan_checks_every_admitted_task_not_only_the_planned_one() -> None:
    policy = _policy({"task": {"standard": "m"}}, {"task:standard": ["a"]})
    router = PolicyRouter(policy, clock=lambda: NOW)
    first, second, third = _task("standard"), _task("reasoning"), _task(None)
    second.id, third.id = "TASK-2", "TASK-3"
    report = build_plan(_plan_workflow(), router=router, task=first, check_tasks=[first, second, third])
    assert [p.split(":")[0] for p in report.problems] == ["task TASK-2", "task TASK-3"]
    assert "reasoning" in report.problems[0] and "no tier" in report.problems[1]


def test_dop_plan_names_a_second_starting_task_no_route_covers(tmp_path: Path) -> None:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "entry": "main",
                "tasks": {"provider": "yaml"},
                "modules": {"impl": {"type": "agent", "requires": "llm(task:{{task.tier}})", "prompt": "x"}},
                "flows": {"main": [{"use": "impl"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "TASK-1", "title": "a", "status": "ready", "tier": "standard"},
                    {"id": "TASK-2", "title": "b", "status": "ready", "tier": "reasoning"},
                ]
            }
        ),
        encoding="utf-8",
    )
    pol = _policy_file(
        tmp_path,
        {"a": {"harness": "claude", "models": {"task": {"standard": "m"}}}},
        {"task:standard": ["a"]},
    )
    result = CliRunner().invoke(
        app,
        ["plan", str(wf), "--policy", str(pol), "--tasks", str(tasks), "--repo", str(tmp_path),
         "--runs-dir", str(tmp_path / "runs")],
        env=ENV,
    )
    assert result.exit_code == 0, result.output
    out = " ".join(result.output.split())
    assert "Unroutable" in out and "TASK-2" in out and "reasoning" in out
    assert "TASK-1: node" not in out


# ------------------------------------------------------------------ the node fails at run time


@pytest.mark.parametrize(("tier", "reason"), [("reasoning", "tier 'reasoning'"), (None, "no tier")])
def test_a_node_whose_tier_no_route_covers_fails_with_the_reason(
    tmp_path: Path, tier: str | None, reason: str
) -> None:
    import asyncio

    from test_engine_and_cli import FakeHarness

    from dopflow.engine import StepEngine
    from dopflow.journal import EventJournal, NodeStartedEvent, NodeWaitingEvent, RunCompletedEvent
    from dopflow.protocols import SessionResult
    from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

    task: dict[str, Any] = {"id": "TASK-1", "title": "t", "status": "ready"}
    tasks = FakeTaskProvider([{**task, **({"tier": tier} if tier else {})}])
    sessions: list[object] = []

    async def handler(req: object, on_event: object) -> SessionResult:
        sessions.append(req)
        return SessionResult(ok=True, session_id="s", text="done")

    policy = _policy({"task": {"standard": "m"}}, {"task:standard": ["a"]})
    engine = StepEngine(
        _plan_workflow(),
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(policy, clock=lambda: NOW),
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        harness_factory=lambda name: FakeHarness(name, handler),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is False
    assert "cannot be routed" in (outcome.error or "") and reason in (outcome.error or "")
    events = EventJournal(outcome.events_path.parent).read_events()
    assert sessions == []  # no session started
    assert not [e for e in events if isinstance(e, NodeStartedEvent | NodeWaitingEvent)]  # nothing waited or parked
    assert not outcome.parked
    completed = [e for e in events if isinstance(e, RunCompletedEvent)]
    assert [c.ok for c in completed] == [False]
    assert "node main/impl cannot be routed" in (completed[0].error or "") and reason in (completed[0].error or "")
