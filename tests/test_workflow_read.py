"""`description:` in the workflow, `dop validate`'s findings at their place, the outputs' readers,
and `dopflow.plugin`'s read of a workflow for review (`read_workflow`, `read_journaled_workflow`)."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from dopflow.engine.resume_config import module_fingerprint
from dopflow.plugin import read_journaled_workflow, read_workflow
from dopflow.schema import ModuleSpec, WorkflowSpec
from dopflow.validation import all_prompt_texts, output_readers, validate_workflow

WORKFLOW = """\
version: 1
name: sample
description: Builds each task in a lane of its own and lands it.
entry: wave
tasks:
  provider: not-installed-here
scheduler:
  land: land
modules:
  plan:
    type: agent
    description: Writes the plan a task is built by.
    prompt: prompts/plan.md
    access: read-only
    requires: "llm(plan:{{task.tier}})"
    outputs: [plan.steps, {name: plan.risk, enum: [low, high]}]
  implement:
    type: agent
    prompt: prompts/implement.md
    requires: "llm(task:{{task.tier}})"
  test: {type: exec, cmd: "pytest -q", outputs: [tests.failed]}
  review:
    type: agent
    prompt: prompts/review.md
    access: read-only
    outputs: [review.findings, review.summary]
  merge: {type: exec, cmd: "true", lock: base}
flows:
  wave:
    - {id: lanes, type: pool, items: wave.units, run: unit, concurrency: 3}
  unit:
    description: One task from its plan to a reviewed commit.
    steps:
      - use: plan
      - use: implement
        description: Builds what the plan lists.
      - use: test
        on_fail: {goto: implement, session: resume, max: 2}
      - use: review
        when: "plan.risk == 'high'"
        on_findings: {goto: implement, max: 3, stop_on_stagnation: true}
  land:
    - use: merge
  spare:
    - use: merge
"""

PROMPTS = {
    "plan.md": "Plan {{task.title}}.",
    "implement.md": "Build {{plan.steps}}; fix {{review.findings}} and {{tests.failed}}.",
    "review.md": "Review the diff.",
}

POLICY = """\
accounts:
  seat-a:
    harness: claude
    models: {plan: {low: sonnet, high: opus}, task: {low: sonnet, high: opus}, review: opus}
  seat-b:
    harness: claude
    opt_in: true
    models: {plan: {low: haiku, high: sonnet}, task: {low: haiku, high: sonnet}, review: sonnet}
routes:
  plan: {accounts: [seat-a, seat-b], prefer: order}
  "task:high": {accounts: [seat-a]}
  "task:low": {accounts: [seat-b, seat-a]}
experiments:
  seats:
    applies_to: "task:high"
    arms:
      solo: {account: seat-a}
      pair: {account: seat-a, flow: spare}
notifiers: [not-installed-here]
"""


def _write(tmp_path: Path, workflow: str = WORKFLOW) -> Path:
    path = tmp_path / "workflow.yaml"
    path.write_text(workflow, encoding="utf-8")
    (tmp_path / "prompts").mkdir(exist_ok=True)
    for name, text in PROMPTS.items():
        (tmp_path / "prompts" / name).write_text(text, encoding="utf-8")
    return path


def _spec(text: str = WORKFLOW) -> WorkflowSpec:
    import yaml

    return WorkflowSpec.model_validate(yaml.safe_load(text), context={"unchecked_plugins": True})


def test_descriptions_load_at_the_workflow_a_flow_a_module_and_a_step() -> None:
    wf = _spec()
    assert wf.description == "Builds each task in a lane of its own and lands it."
    assert wf.flow_descriptions == {"unit": "One task from its plan to a reviewed commit."}
    assert [s.step_id for s in wf.flows["unit"]] == ["plan", "implement", "test", "review"]
    assert wf.modules["plan"].description == "Writes the plan a task is built by."
    assert wf.flows["unit"][1].description == "Builds what the plan lists."
    # a spec dumped and read again keeps its flow descriptions
    again = WorkflowSpec.model_validate(wf.model_dump(by_alias=True, exclude_unset=True), context={"unchecked_plugins": True})
    assert again.flow_descriptions == wf.flow_descriptions


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("description: Builds each", "description: '  '\n#"), "description is empty"),
        (("    steps:\n      - use: plan", "    order: 1\n    steps:\n      - use: plan"), "takes description and steps, not order"),
        (("  land:\n    - use: merge", "  land: {description: Lands the lane.}"), "lists its steps under steps"),
    ],
)
def test_a_blank_description_or_a_flow_mapping_with_other_keys_fails(change: tuple[str, str], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _spec(WORKFLOW.replace(*change))


def test_a_description_changes_no_module_fingerprint(tmp_path: Path) -> None:
    plain = ModuleSpec(type="exec", cmd="true")
    described = ModuleSpec(type="exec", cmd="true", description="Says yes.")
    assert module_fingerprint(plain, tmp_path) == module_fingerprint(described, tmp_path)


def test_the_flow_order_follows_the_run_and_ends_with_the_flows_nothing_runs() -> None:
    wf = _spec()
    assert wf.reached_flows() == ["wave", "unit", "land"]
    assert wf.flow_order() == ["wave", "unit", "land", "spare"]


def test_validate_places_each_finding_and_warns_of_a_placeholder_in_a_description(tmp_path: Path) -> None:
    text = WORKFLOW.replace("Builds what the plan lists.", "Builds {{plan.steps}}.")
    path = _write(tmp_path, text.replace("fix {{review.findings}} and ", "fix "))
    (tmp_path / "prompts" / "implement.md").write_text("Build {{plan.steps}}; fix {{tests.failed}}.", encoding="utf-8")
    report = validate_workflow(_spec(path.read_text(encoding="utf-8")), tmp_path)
    places = {(i.severity, i.flow, i.step, i.module) for i in report.issues}
    assert ("error", "unit", "review", None) in places  # on_findings loops to a prompt that never reads them
    assert ("warning", None, None, "review") in places  # review.summary: nothing reads it
    assert ("warning", "unit", "implement", None) in places  # the placeholder in a description
    assert [i.message for i in report.issues if i.severity == "error"] == report.errors
    assert [i.message for i in report.issues if i.severity == "warning"] == report.warnings
    assert any("description reaches no prompt" in w for w in report.warnings)


def test_output_readers_name_each_place_that_reads_an_output(tmp_path: Path) -> None:
    _write(tmp_path)
    wf = _spec()
    readers = output_readers(wf, all_prompt_texts(wf, tmp_path))
    assert [(r.kind, r.module) for r in readers["plan.steps"]] == [("prompt", "implement")]
    assert [(r.kind, r.flow, r.step) for r in readers["plan.risk"]] == [("when", "unit", "review")]
    assert readers["review.summary"] == []


def test_read_workflow_reads_modules_prompts_outputs_and_findings(tmp_path: Path) -> None:
    path = _write(tmp_path)
    read = read_workflow(path)
    assert read.valid and read.workflow.description == "Builds each task in a lane of its own and lands it."
    assert read.workflow.flow_descriptions == {"unit": "One task from its plan to a reviewed commit."}
    assert read.flow_order == ["wave", "unit", "land", "spare"] and read.unreached == ["spare"]
    pool = read.workflow.flows["wave"][0]
    assert (pool.type, pool.run, pool.items, pool.concurrency) == ("pool", "unit", "wave.units", 3)
    implement = read.modules["implement"]
    assert implement.prompt_file and implement.prompt_text == PROMPTS["implement.md"]
    assert implement.placeholders == ["plan.steps", "review.findings", "tests.failed"]
    assert implement.used_by == ["unit/implement"]
    assert [(o.key, o.enum) for o in read.modules["plan"].outputs] == [("plan.steps", None), ("plan.risk", ["low", "high"])]
    outputs = {o.key: o for o in read.outputs}
    assert outputs["review.summary"].unread and outputs["review.summary"].modules == ["review"]
    assert not outputs["plan.risk"].unread and outputs["plan.risk"].readers[0].step == "review"
    assert outputs["lanes.landed"].steps == ["wave/lanes"] and not outputs["lanes.landed"].unread
    first = read.issues[0]
    assert first.severity == "warning" and "task provider 'not-installed-here' is not installed here" in first.message
    assert any(i.module == "review" and "review.summary" in i.message for i in read.issues)
    assert read.routes == {} and read.policy is None


def test_a_missing_prompt_file_reads_as_the_text_the_engine_sends(tmp_path: Path) -> None:
    path = _write(tmp_path)
    (tmp_path / "prompts" / "review.md").unlink()
    review = read_workflow(path).modules["review"]
    assert not review.prompt_file and review.prompt_text == "prompts/review.md"


def test_read_workflow_routes_each_agent_module_by_the_policy(tmp_path: Path) -> None:
    path = _write(tmp_path)
    policy = tmp_path / "policy.yaml"
    policy.write_text(POLICY, encoding="utf-8")
    read = read_workflow(path, policy)
    assert read.policy_error is None and set(read.routes) == {"plan", "implement", "review"}
    plan = read.routes["plan"]
    assert plan.kind == "plan" and [t.tier for t in plan.tiers] == ["high", "low", None]
    high = plan.tiers[0]
    assert (high.route, high.prefer) == ("plan", "order")
    assert [(a.account, a.model, a.opt_in, a.automatic) for a in high.accounts] == [
        ("seat-a", "opus", False, True),
        ("seat-b", "sonnet", True, False),
    ]
    task = {t.tier: t for t in read.routes["implement"].tiers}
    assert task["high"].experiments == ["seats"] and task["low"].experiments == []
    assert [a.account for a in task["low"].accounts] == ["seat-b", "seat-a"]
    assert read.experiments["seats"].arms["pair"].flow == "spare"


def test_a_policy_that_does_not_read_says_why(tmp_path: Path) -> None:
    path = _write(tmp_path)
    policy = tmp_path / "policy.yaml"
    policy.write_text("accounts: [not, a, mapping]\n", encoding="utf-8")
    read = read_workflow(path, policy)
    assert read.routes == {} and read.policy_error and "accounts" in read.policy_error


def test_a_workflow_that_does_not_load_still_reads_with_its_errors_in_place(tmp_path: Path) -> None:
    path = _write(tmp_path, WORKFLOW.replace("on_fail: {goto: implement, session: resume, max: 2}", "on_fail: {goto: implement, max: 0}"))
    read = read_workflow(path)
    assert not read.valid
    assert [(i.severity, i.flow, i.step) for i in read.issues] == [("error", "unit", "test")]
    assert "max" in read.issues[0].message
    assert [s.step_id for s in read.workflow.flows["unit"]] == ["plan", "implement", "test", "review"]
    assert read.modules["implement"].prompt_text == PROMPTS["implement.md"]


def test_the_journaled_workflow_reads_its_prompts_beside_the_file_it_was_copied_from(tmp_path: Path) -> None:
    source = _write(tmp_path)
    runs = tmp_path / "runs"
    run_dir = runs / "20261201-1000-aaaa"
    (run_dir / "artifacts").mkdir(parents=True)
    (run_dir / "artifacts" / "workflow-1.yaml").write_text(WORKFLOW, encoding="utf-8")
    start = {
        "ts": "2026-12-01T10:00:00.000000Z",
        "event": "run_started",
        "run_id": run_dir.name,
        "workflow": "sample",
        "entry": "wave",
        "workflow_file": {"path": str(source), "sha256": "x", "copy_path": "artifacts/workflow-1.yaml"},
    }
    (run_dir / "events.jsonl").write_text(json.dumps(start) + "\n", encoding="utf-8")
    read = read_journaled_workflow(runs, run_dir.name)
    assert read is not None and read.run_id == run_dir.name and read.source_path == str(source)
    assert read.workflow_dir == str(tmp_path) and read.source_changed is False
    assert read.modules["implement"].prompt_text == PROMPTS["implement.md"]
    source.write_text(WORKFLOW + "\n# edited\n", encoding="utf-8")
    assert read_journaled_workflow(runs, run_dir.name).source_changed is True  # type: ignore[union-attr]
    with pytest.raises(LookupError):
        read_journaled_workflow(runs, "nope")


@pytest.mark.parametrize(("text", "error"), [("- a list\n", TypeError), ("name: [unclosed\n", ValueError)])
def test_read_workflow_refuses_a_file_that_is_no_workflow_mapping(tmp_path: Path, text: str, error: type) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(error, match="workflow.yaml"):
        read_workflow(path)


BOARD = """\
tasks:
  provider: not-installed-here
  options: {board: docs}
  blocked_label: parked
  transitions:
    landed: {to: done, labels: {remove: [impl]}}
    parked: {to: todo, labels: {add: [parked]}, comment: "Ask: {{transition.reason}}"}
    success: null
  comments:
    - {node: review, template: "{{output.review.summary}}"}
intake:
  labels: [impl]
units:
  by: label
  label_prefix: "unit:"
"""


def test_read_workflow_reads_what_the_workflow_takes_from_the_board_and_writes_to_it(tmp_path: Path) -> None:
    board = read_workflow(_write(tmp_path, WORKFLOW.replace("tasks:\n  provider: not-installed-here\n", BOARD))).board
    assert board is not None
    assert (board.provider, board.installed, board.options) == ("not-installed-here", False, {"board": "docs"})
    assert (board.intake_status, board.intake_labels, board.units_by, board.units_label_prefix) == (["ready"], ["impl"], "label", "unit:")
    assert [(t.event, t.to, t.add_labels, t.remove_labels) for t in board.transitions] == [
        ("start", "in_progress", [], []),
        ("landed", "done", [], ["impl"]),
        ("parked", "todo", ["parked"], []),
    ]
    assert board.transitions[2].comment == "Ask: {{transition.reason}}"
    assert (board.blocked_label, board.comment_steps) == ("parked", ["review"])


def test_a_workflow_that_does_not_load_still_reads_its_board(tmp_path: Path) -> None:
    broken = WORKFLOW.replace("max: 2}", "max: 0}").replace("tasks:\n  provider: not-installed-here\n", BOARD)
    read = read_workflow(_write(tmp_path, broken))
    assert not read.valid
    assert read.board is not None and read.board.units_by == "label"


def test_a_module_reads_its_park_and_retry_exit_codes(tmp_path: Path) -> None:
    path = _write(tmp_path)
    text = path.read_text(encoding="utf-8").replace(
        '  test: {type: exec, cmd: "pytest -q", outputs: [tests.failed]}',
        '  test: {type: exec, cmd: "pytest -q", outputs: [tests.failed], park_on_exit: 79,'
        " retry_on_exit: {codes: [76, 78], max: 2, wait_seconds: 30}}",
    )
    path.write_text(text, encoding="utf-8")
    read = read_workflow(path).modules
    assert read["test"].park_on_exit == 79
    retry = read["test"].retry_on_exit
    assert retry is not None and (retry.codes, retry.max, retry.wait_seconds) == ([76, 78], 2, 30)
    assert read["review"].retry_on_exit is None


SWITCH_WORKFLOW = """\
version: 1
name: arms
entry: unit
tasks:
  provider: not-installed-here
modules:
  pick: {type: exec, cmd: "true", outputs: [{name: build.path, enum: [as-written, reviewed, one-agent]}]}
  plan: {type: exec, cmd: "true"}
  one: {type: exec, cmd: "true"}
  commit: {type: exec, cmd: "true"}
flows:
  unit:
    - use: pick
    - id: build
      type: switch
      by: build.path
      cases:
        one-agent: build-one
      default: build-planned
    - use: commit
  build-planned:
    - use: plan
  build-one:
    - use: one
"""


def test_switch_step_reads_by_cases_default_and_reaches_case_flows(tmp_path: Path) -> None:
    read = read_workflow(_write(tmp_path, SWITCH_WORKFLOW))
    steps = {s.step_id: s for s in read.workflow.flows["unit"]}
    sw = steps["build"]
    assert sw.type == "switch"
    assert sw.by == "build.path"
    assert sw.cases == {"one-agent": "build-one"}
    assert sw.default == "build-planned"
    assert read.flow_order == ["unit", "build-one", "build-planned"]
    assert read.unreached == []
    outputs = {o.key: o for o in read.outputs}
    by_readers = [r for r in outputs["build.path"].readers if r.kind == "by"]
    assert [(r.flow, r.step) for r in by_readers] == [("unit", "build")]
