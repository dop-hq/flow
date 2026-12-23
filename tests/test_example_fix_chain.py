"""The build example's wave chains the integration review into fix lanes: the review delivers
findings, a triage turns them into task drafts, `file-fixes` creates them, and the fix pool runs
those the intake admits (ADR-0005)."""

from pathlib import Path

from tracked_files import tracked

from dopflow.engine.context import render_template
from dopflow.outputs import DEPRECATED_OUTPUTS
from dopflow.protocols import Task
from dopflow.rules import BuiltinRules
from dopflow.schema import load_workflow
from dopflow.validation import validate_workflow

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "build.yaml"
CHAIN = ["integration-review", "fix-triage", "file-fixes", "fix-lanes"]


def _steps() -> dict[str, object]:
    wf = load_workflow(EXAMPLE)
    return {s.step_id: s for s in wf.flows[wf.entry]}


def test_the_build_example_chains_review_triage_file_fixes_and_fix_lanes() -> None:
    wf = load_workflow(EXAMPLE)
    ids = [s.step_id for s in wf.flows[wf.entry]]
    assert [i for i in ids if i in CHAIN] == CHAIN
    steps = {s.step_id: s for s in wf.flows[wf.entry]}

    review = wf.modules[steps["integration-review"].use]  # type: ignore[index]
    assert review.type == "agent" and review.outputs == ["review.findings"]

    triage = wf.modules[steps["fix-triage"].use]  # type: ignore[index]
    assert triage.type == "agent" and triage.access == "read-only"
    assert triage.outputs == ["fix.tasks"]
    prompt = (EXAMPLE.parent / (triage.prompt or "")).read_text(encoding="utf-8")
    assert "{{history.review.findings}}" in prompt
    assert "ready" in prompt and "todo" in prompt

    file_fixes = steps["file-fixes"]
    assert file_fixes.type == "file-tasks" and file_fixes.when is None
    assert (file_fixes.from_, file_fixes.into) == ("fix.tasks", "fix.created")
    assert "wave:{{wave.id}}" in (file_fixes.labels or [])

    pool = steps["fix-lanes"]
    assert pool.type == "pool" and pool.items == "fix.created"
    assert pool.when is not None and "fix.created" in pool.when


def test_the_build_example_reads_no_review_output_the_chain_replaced() -> None:
    text = EXAMPLE.read_text(encoding="utf-8") + "".join(
        p.read_text(encoding="utf-8") for p in tracked("examples/prompts/*.md")
    )
    for gone in ["review.fix_units", "review.has_fix_tasks", *DEPRECATED_OUTPUTS]:
        assert gone not in text


def test_file_fixes_labels_let_the_intake_admit_a_ready_fix_task_and_keep_a_todo_one_out() -> None:
    wf = load_workflow(EXAMPLE)
    step = _steps()["file-fixes"]
    labels = [render_template(lab, {"wave": {"id": "w-1"}}) for lab in step.labels or []]  # type: ignore[attr-defined]
    assert "wave:w-1" in labels
    assert set(wf.intake.labels) <= set(labels)
    rules = BuiltinRules(intake=wf.intake)
    assert rules.intake(Task(id="T-9", title="fix", status="ready", labels=labels)) is None
    assert rules.intake(Task(id="T-10", title="fix", status="todo", labels=labels)) is not None


def test_dop_validate_passes_the_build_example_without_a_warning_on_the_chain() -> None:
    report = validate_workflow(load_workflow(EXAMPLE), EXAMPLE.parent)
    assert report.errors == []
    chain = ["review.findings", "fix.tasks", "fix.created", "integration-review", "fix-triage", "file-fixes"]
    assert [w for w in report.warnings if any(name in w for name in chain)] == []


def test_the_build_examples_pools_run_the_flow_with_the_reviews_and_every_flow_is_reached() -> None:
    wf = load_workflow(EXAMPLE)
    assert [s.run for _, s in wf.wave_pools()] == ["task-steps", "task-steps"]
    assert [f for f in wf.flows if f not in wf.reached_flows()] == []
