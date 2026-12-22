"""An account's model entry may carry an effort (`{model, effort}`): the session of a route that
takes the entry runs with it, and `dop plan` shows it beside the model."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from test_limit_retry import Clock, _engine, _events
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine.plan import build_plan
from dopflow.protocols import EventCallback, RouteRequest, SessionRequest, SessionResult, Task
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_workflow
from dopflow.validation import validate_policy

ENV = {"COLUMNS": "300"}
NOW = 1_700_000_000.0

SIZED = {
    "review": {
        "large": {"model": "opus", "effort": "max"},
        "small": {"model": "opus", "effort": "low"},
    },
    "task": "sonnet",
    "repair": {"model": "claude-opus-5-5-low", "effort": "high"},
}


def _policy(models: dict[str, Any], harness: str = "claude", **extra: Any) -> PolicySpec:
    return PolicySpec.model_validate({"accounts": {"a": {"harness": harness, "models": models}}, **extra})


def _router(spec: PolicySpec) -> PolicyRouter:
    return PolicyRouter(spec, clock=lambda: NOW)


def _workflow(tmp_path: Path) -> Path:
    path = tmp_path / "workflow.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "sized-review",
                "entry": "build",
                "modules": {
                    "large": {"type": "agent", "requires": "llm(review:large)", "prompt": "review"},
                    "small": {"type": "agent", "requires": "llm(review:small)", "prompt": "review"},
                },
                "flows": {"build": [{"use": "large"}, {"use": "small"}]},
            }
        ),
        encoding="utf-8",
    )
    return path


def _spec(tmp_path: Path) -> WorkflowSpec:
    return load_workflow(_workflow(tmp_path))


@pytest.mark.parametrize(
    ("kind", "tier", "expected"),
    [
        ("review", "large", ("opus", "max")),
        ("review", "small", ("opus", "low")),
        ("task", "large", ("sonnet", None)),
        # the entry's effort wins over the model name's suffix
        ("repair", None, ("claude-opus-5-5", "high")),
    ],
)
def test_the_route_takes_the_effort_of_the_model_entry(
    kind: str, tier: str | None, expected: tuple[str, str | None]
) -> None:
    dec = _router(_policy(SIZED)).preview(RouteRequest(kind=kind, tier=tier, task_id="T"))
    assert (dec.model, dec.effort) == expected


def test_a_requested_effort_wins_over_the_entry() -> None:
    req = RouteRequest(kind="review", tier="large", task_id="T", effort_override="medium")
    assert _router(_policy(SIZED)).preview(req).effort == "medium"


def test_a_requested_model_takes_no_effort_from_the_entry() -> None:
    req = RouteRequest(kind="review", tier="large", task_id="T", model_override="sonnet")
    dec = _router(_policy(SIZED)).preview(req)
    assert (dec.model, dec.effort) == ("sonnet", None)


@pytest.mark.parametrize(
    "entry",
    [{"effort": "high"}, {"model": "opus", "efort": "high"}, {"model": "opus", "effort": ""}],
)
def test_a_malformed_model_entry_fails_the_policy(entry: dict[str, str]) -> None:
    for models in ({"review": entry}, {"review": {"large": entry}}):
        with pytest.raises(ValidationError):
            _policy(models)


def test_the_tiers_of_a_policy_include_those_of_model_entries() -> None:
    assert _policy(SIZED).tiers() == {"large", "small"}


def test_the_session_runs_with_the_effort_of_the_model_entry(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="sess-1", text="done", tokens=20)

    engine, reqs = _engine(tmp_path, Clock(), handler)
    assert engine.router is not None
    for account in engine.router.spec.accounts.values():
        account.models["task"] = _policy({"task": {"model": "opus", "effort": "xhigh"}}).accounts["a"].models["task"]
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok is True, outcome.error
    assert [(r.model, r.effort) for r in reqs] == [("opus", "xhigh")]
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.model, s.effort) for s in starts] == [("opus", "xhigh")]


def test_plan_holds_model_and_effort_per_node(tmp_path: Path) -> None:
    report = build_plan(_spec(tmp_path), router=_router(_policy(SIZED)), task=Task(id="T", title="t"))
    assert [(s.step_id, s.model, s.effort) for s in report.steps] == [
        ("large", "opus", "max"),
        ("small", "opus", "low"),
    ]


def test_dop_plan_prints_model_and_effort_per_node(tmp_path: Path) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump({"accounts": {"a": {"harness": "claude", "models": SIZED}}}), encoding="utf-8")
    res = CliRunner().invoke(
        app, ["plan", str(_workflow(tmp_path)), "--policy", str(policy)], env=ENV, catch_exceptions=False
    )
    assert res.exit_code == 0, res.output
    assert "a (claude:opus, effort max)" in res.output
    assert "a (claude:opus, effort low)" in res.output


def test_validate_names_an_effort_the_runner_cannot_apply(tmp_path: Path) -> None:
    """agy takes a model name with an effort suffix as it is and gets no effort flag."""
    models = {"review": {"large": {"model": "gemini-4-neon-high", "effort": "low"}, "small": "gemini-4-neon-low"}}
    errors = validate_policy(_spec(tmp_path), _policy(models, harness="agy")).errors
    assert len(errors) == 1
    assert "models.review.large" in errors[0] and "gemini-4-neon-high" in errors[0]
    assert validate_policy(_spec(tmp_path), _policy(SIZED)).errors == []
