from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from dopflow.schema import PolicySpec, RouteOverride, WorkflowSpec, load_policy, load_workflow

EXAMPLES = Path(__file__).parent.parent / "examples"
FIXTURES = Path(__file__).parent / "fixtures"


def test_example_workflow_and_policy_load() -> None:
    wf = load_workflow(EXAMPLES / "build.yaml")
    assert wf.name == "build"
    assert "build" in wf.flows
    assert "task-steps" in wf.flows

    assert wf.modules["unit-controller"].type == "agent"

    pol = load_policy(EXAMPLES / "policy.yaml")
    assert pol.accounts["claude-sub"].stop_at.five_hour == 0.80
    exp = pol.experiments["exp-agy-solo-vs-claude-seats"]
    assert exp.hypothesis is not None
    assert exp.min_samples_per_arm == 10
    assert pol.locks == {"tests": 2}
    assert "human_defects_per_task" in exp.metrics


def test_controller_module_type_is_rejected_with_hint_to_agent() -> None:
    # ADR-0001 P1: a session is opaque, so a "controller" is just an agent.
    with pytest.raises(ValidationError, match="type: agent"):
        WorkflowSpec.model_validate(
            {
                "name": "legacy",
                "modules": {"c": {"type": "controller", "prompt": "p.md"}},
                "flows": {"build": [{"use": "c"}]},
            }
        )


def test_review_module_type_is_rejected_with_hint_to_agent_or_exec() -> None:
    # a review is a role (CONTEXT.md): a session whose declared output is review.findings
    with pytest.raises(ValidationError, match="type: agent or type: exec"):
        WorkflowSpec.model_validate(
            {
                "name": "legacy",
                "modules": {"r": {"type": "review", "access": "read-only"}},
                "flows": {"build": [{"use": "r"}]},
            }
        )


def test_no_review_node_type_or_review_adapter() -> None:
    import dopflow.engine
    import dopflow.protocols
    from dopflow.schema import ModuleType

    assert set(get_args(ModuleType)) == {"exec", "agent"}
    assert not hasattr(dopflow.protocols, "ReviewAdapter")
    assert not hasattr(dopflow.protocols, "ReviewRequest")
    assert not hasattr(dopflow.engine.StepEngine, "_run_review")


def test_workflows_express_reviews_as_agent_or_exec_modules() -> None:
    repo = Path(__file__).parent.parent
    for path in (repo / "dopflow.yaml", EXAMPLES / "build.yaml"):
        wf = load_workflow(path)
        reviews = {n: m for n, m in wf.modules.items() if "review.findings" in m.outputs}
        assert reviews, path
        assert {m.type for m in reviews.values()} <= {"agent", "exec"}
    example = load_workflow(EXAMPLES / "build.yaml")
    assert example.modules["review-tests"].type == "exec"


def test_workflow_rejects_unknown_module_and_unbounded_loops() -> None:
    with pytest.raises(ValidationError, match="unknown module"):
        WorkflowSpec.model_validate(
            {
                "name": "bad",
                "modules": {"a": {"type": "exec", "cmd": "echo hi"}},
                "flows": {"build": [{"use": "missing"}]},
            }
        )

    with pytest.raises(ValidationError):
        WorkflowSpec.model_validate(
            {
                "name": "bad-loop",
                "modules": {"a": {"type": "exec", "cmd": "echo hi"}},
                "flows": {
                    "build": [
                        {"use": "a", "on_fail": {"goto": "a", "max": 0}},
                    ]
                },
            }
        )


def test_a_route_may_list_an_opt_in_account_and_an_experiment_arm_may_not() -> None:
    accounts = {"cl": {"harness": "claude"}, "mt": {"harness": "metered", "opt_in": True}}
    pol = PolicySpec.model_validate({"accounts": accounts, "routes": {"task:standard": ["cl", "mt"]}})
    assert pol.accounts["mt"].opt_in and not pol.accounts["cl"].opt_in

    with pytest.raises(ValidationError, match="account 'mt' is opt_in, which no experiment arm targets"):
        PolicySpec.model_validate(
            {
                "accounts": accounts,
                "experiments": {
                    "exp1": {
                        "applies_to": "task:standard",
                        "arms": {"a": {"account": "cl"}, "b": {"account": "mt"}},
                    }
                },
            }
        )


def test_allow_harness_names_a_harness_with_an_opt_in_account() -> None:
    pol = PolicySpec.model_validate(
        {"accounts": {"cl": {"harness": "claude"}, "mt": {"harness": "metered", "opt_in": True}}}
    )
    override = RouteOverride.parse(pol, allow_harnesses=["metered", "metered"])
    assert override.allow_harnesses == ["metered"]
    assert override.describe() == "--allow-harness metered"
    with pytest.raises(ValueError, match="no account on the harness 'claude' is opt_in .*: metered"):
        RouteOverride.parse(pol, allow_harnesses=["claude"])


def test_dop_validate_shows_the_review_type_hint_intact(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from dopflow.cli import app

    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: legacy\nmodules:\n  r: {type: review, outputs: [review.findings]}\nflows:\n  build: [{use: r}]\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "whose outputs declare review.findings); use type: agent or type: exec" in res.output
    assert "input_value='review'" in res.output


def test_module_rejects_unknown_fields_including_reuse_by(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from dopflow.cli import app
    from dopflow.schema import ModuleSpec

    assert "reuse_by" not in ModuleSpec.model_fields

    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: bad\n"
        "modules:\n"
        "  verify:\n"
        "    type: exec\n"
        "    cmd: 'pytest'\n"
        "    reuse_by: git.tree\n"
        "flows:\n"
        "  build: [{use: verify}]\n",
        encoding="utf-8",
    )
    res = CliRunner().invoke(app, ["validate", str(wf_file)], env={"COLUMNS": "300"})
    assert res.exit_code == 1
    assert "reuse_by" in res.output
    assert "Extra inputs are not permitted" in res.output


def test_every_example_workflow_validates() -> None:
    from tracked_files import tracked

    from dopflow.validation import validate_workflow

    # only shipped files: the operator may keep git-ignored workflows of their own in examples/
    workflows = [p for p in tracked("examples/*.yaml") if "flows:" in p.read_text()]
    assert workflows
    for path in workflows:
        report = validate_workflow(load_workflow(path), path.parent)
        assert report.errors == [], path
    load_policy(EXAMPLES / "policy.yaml")


def test_no_shipped_file_names_a_project_build_tool() -> None:
    import subprocess

    repo = EXAMPLES.parent
    project = "mar" + "li"  # split so this test does not match itself
    hits = subprocess.run(
        ["git", "grep", "-l", "-E", f"{project} (run|build|review)|{project}-build",
         "--", "."],
        check=False, cwd=repo, capture_output=True, text=True,
    ).stdout.split()
    assert hits == []


def _flow_with(when: str | None = None, on_fail_when: str | None = None) -> dict[str, object]:
    step: dict[str, object] = {"use": "a"}
    if when is not None:
        step["when"] = when
    if on_fail_when is not None:
        step["on_fail"] = {"goto": "a", "max": 1, "when": on_fail_when}
    return {
        "name": "grouping",
        "modules": {"a": {"type": "exec", "cmd": "true", "outputs": ["x.ok", "y.ok", "z.ok"]}},
        "flows": {"build": [step]},
    }


@pytest.mark.parametrize(
    ("when", "on_fail_when", "what"),
    [
        ("x.ok and (y.ok or z.ok)", None, "when"),
        (None, "(x.ok)", "on_fail.when"),
    ],
)
def test_a_condition_with_a_parenthesis_fails_validation(when: str | None, on_fail_when: str | None, what: str) -> None:
    # eval_when has no grouping: `(y.ok` and `z.ok)` would be names that read None, so the
    # condition would be false for every run instead of failing.
    with pytest.raises(ValidationError, match=rf"flow 'build' step 'a': {what} .* holds a parenthesis"):
        WorkflowSpec.model_validate(_flow_with(when, on_fail_when))


def test_a_parenthesis_inside_a_quoted_literal_is_a_value() -> None:
    WorkflowSpec.model_validate(_flow_with("x.ok == 'a (b)' or y.ok != \"(c\""))


def test_the_grouping_free_form_evaluates_as_the_grouping_it_replaces() -> None:
    from itertools import product

    from dopflow.engine.context import eval_when

    form = "x.ok and y.ok or x.ok and z.ok"
    WorkflowSpec.model_validate(_flow_with(form))
    for x, y, z in product([True, False], repeat=3):
        ctx = {"x": {"ok": x}, "y": {"ok": y}, "z": {"ok": z}}
        assert eval_when(form, ctx) == (x and (y or z)), (x, y, z)
