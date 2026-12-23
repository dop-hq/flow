"""`dop validate` refuses workflow and policy configuration that has no effect."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from pydantic import BaseModel, ValidationError
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.conditions import ConditionError, parse_condition
from dopflow.engine import eval_when
from dopflow.schema import PolicySpec, WorkflowSpec


def _workflow(*steps: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "name": "w",
        "modules": {
            "a": {"type": "exec", "cmd": "true"},
            "review": {"type": "exec", "cmd": "true", "outputs": ["review.findings"]},
            "typo": {"type": "exec", "cmd": "true", "outputs": ["review.finding"]},
        },
        "flows": {"build": list(steps) or [{"use": "a"}], "sub": [{"use": "a"}]},
        **extra,
    }


def _policy(**extra: Any) -> dict[str, Any]:
    return {"accounts": {"x": {"harness": "claude"}, "y": {"harness": "claude"}}, **extra}


def _models(annotation: Any, seen: set[type[BaseModel]]) -> Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return
        seen.add(annotation)
        yield annotation
        for field in annotation.model_fields.values():
            yield from _models(field.annotation, seen)
    for arg in get_args(annotation):
        yield from _models(arg, seen)


def test_every_workflow_and_policy_model_forbids_unknown_keys() -> None:
    seen: set[type[BaseModel]] = set()
    models = [*_models(WorkflowSpec, seen), *_models(PolicySpec, seen)]
    assert [m.__name__ for m in models if m.model_config.get("extra") != "forbid"] == []


def _arms(**arm: Any) -> dict[str, Any]:
    return {"e": {"applies_to": "task", "arms": {"one": {"account": "x", **arm}, "two": {"account": "y"}}}}


@pytest.mark.parametrize(
    ("spec", "data", "path"),
    [
        (WorkflowSpec, _workflow(schedulr={}), "schedulr"),
        (WorkflowSpec, _workflow({"use": "review", "on_finding": {"goto": "review", "max": 1}}), "flows.build.0.on_finding"),
        (WorkflowSpec, _workflow({"use": "a", "on_fail": {"call": "a", "max": 1, "sesion": "fresh"}}), "flows.build.0.on_fail.sesion"),
        (WorkflowSpec, _workflow(intake={"exclude_label": []}), "intake.exclude_label"),
        (WorkflowSpec, _workflow(units={"lable_prefix": "x"}), "units.lable_prefix"),
        (PolicySpec, _policy(enforcment={}), "enforcment"),
        (PolicySpec, {"accounts": {"x": {"harness": "claude", "opt-in": True}}}, "accounts.x.opt-in"),
        (PolicySpec, {"accounts": {"x": {"harness": "claude", "stop_at": {"weekly": 0.5}}}}, "accounts.x.stop_at.weekly"),
        (PolicySpec, _policy(policy={"wait_for_reset_up_to_minutes": 1}), "policy.wait_for_reset_up_to_minutes"),
        (PolicySpec, _policy(experiments={"e": {**_arms()["e"], "hypotesis": "h"}}), "experiments.e.hypotesis"),
        (PolicySpec, _policy(experiments=_arms(wieght=1)), "experiments.e.arms.one.wieght"),
    ],
)
def test_an_unknown_key_fails_and_is_named_with_its_path(spec: type[BaseModel], data: dict[str, Any], path: str) -> None:
    with pytest.raises(ValidationError) as info:
        spec.model_validate(data)
    assert [".".join(map(str, e["loc"])) for e in info.value.errors()] == [path]


@pytest.mark.parametrize(
    ("models", "path"),
    [
        ({"task": {"model": "m", "efort": "low"}}, "accounts.x.models.task.efort"),
        ({"task": {"standard": {"model": "m", "efort": "low"}}}, "accounts.x.models.task.standard.efort"),
    ],
)
def test_a_misspelled_key_of_a_model_entry_is_named_with_its_path(models: dict[str, Any], path: str) -> None:
    with pytest.raises(ValidationError) as info:
        PolicySpec.model_validate({"accounts": {"x": {"harness": "claude", "models": models}}})
    assert [".".join(map(str, e["loc"])) for e in info.value.errors()] == [path]


def test_burst_and_pm_stay_free_sections() -> None:
    PolicySpec.model_validate(_policy(burst={"anything": 1}, pm={"other": {}}))


def test_dop_validate_names_the_unknown_key(tmp_path: Path) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(_workflow({"use": "a", "on_finding": {}})), encoding="utf-8")
    result = CliRunner().invoke(app, ["validate", str(path)], env={"COLUMNS": "200"})
    assert result.exit_code != 0
    assert "flows.build.0.on_finding" in result.output


CTX = {"task": {"labels": ["skip-review"], "id": "T", "title": "cats or dogs"}, "diff": {"lines": 500}, "n": -2}


@pytest.mark.parametrize(
    "when",
    [
        "'x' not in task.labels",
        "not diff.lines > 400",
        "diff.lines >= 3",
        "diff.lines < 3",
        "cov.pct == 3.5",
        "build.path in ['x', 'y']",
        "task.tier = 'standard'",
        "a && b",
        "a || b",
        "!a.ok",
        "a AND b",
        "task.id task.tier",
        "a and",
        "or a",
        "not",
        "a == b == c",
        "a ==",
        "'open",
        "a and (b or c)",
    ],
)
def test_a_condition_outside_the_grammar_is_refused(when: str) -> None:
    with pytest.raises(ConditionError):
        parse_condition(when)
    with pytest.raises(ConditionError):
        eval_when(when, CTX)
    for step in ({"use": "a", "when": when}, {"use": "a", "on_fail": {"call": "a", "max": 1, "when": when}}):
        with pytest.raises(ValidationError, match=r"flow 'build' step 'a'"):
            WorkflowSpec.model_validate(_workflow(step))


@pytest.mark.parametrize(
    ("when", "holds"),
    [
        ("not 'skip-review' in task.labels", False),
        ("not 'x' in task.labels", True),
        ("task.title == 'cats or dogs'", True),
        ('task.title != "cats and dogs"', True),
        ("n == -2 and not missing", True),
        ("not not n", True),
        ("missing == None or False", True),
        ("task.id=='T'", True),
    ],
)
def test_a_condition_of_the_grammar_evaluates(when: str, holds: bool) -> None:
    assert eval_when(when, CTX) is holds


@pytest.mark.parametrize(
    "steps",
    [
        [{"use": "a"}, {"use": "a"}],
        [{"use": "a"}, {"use": "review", "id": "a"}],
        [{"use": "review", "id": "a"}, {"use": "a"}],
        [{"type": "subflow", "run": "sub"}, {"type": "subflow", "run": "sub"}],
    ],
)
def test_two_steps_with_one_step_id_are_refused(steps: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError, match=r"duplicate step id"):
        WorkflowSpec.model_validate(_workflow(*steps))


@pytest.mark.parametrize("module", ["a", "typo"])
def test_on_findings_needs_a_declared_findings_output(module: str) -> None:
    step = {"use": module, "on_findings": {"goto": module, "max": 1}}
    with pytest.raises(ValidationError, match=r"on_findings.*findings output"):
        WorkflowSpec.model_validate(_workflow(step))


@pytest.mark.parametrize("edge", ["on_fail", "on_findings"])
@pytest.mark.parametrize(
    "step",
    [
        {"type": "subflow", "run": "sub"},
        {"type": "pool", "id": "p", "run": "sub", "items": "wave.units"},
    ],
)
def test_subflow_and_pool_steps_take_no_edges(step: dict[str, Any], edge: str) -> None:
    with pytest.raises(ValidationError, match=rf"takes no {edge}"):
        WorkflowSpec.model_validate(_workflow({**step, edge: {"call": "a", "max": 1}}))
