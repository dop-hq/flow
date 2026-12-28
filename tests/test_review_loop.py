"""Adaptive `on_findings` loop: min_severity, stop_on_stagnation, exhausted, and review memory."""

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_task_transitions import FakeTasks
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import ExecResult, StepEngine, build_plan
from dopflow.journal import EventJournal, LoopEndedEvent
from dopflow.outputs import validate_value
from dopflow.protocols import Finding
from dopflow.schema import EdgeSpec, WorkflowSpec, load_workflow
from dopflow.testing import FakeWorkspaceProvider

REPO = Path(__file__).resolve().parents[1]


def _wf(edge: dict[str, Any], review_cmd: str = "rev") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {"type": "exec", "cmd": review_cmd, "outputs": ["review.findings"]},
                "commit": {"type": "exec", "cmd": "commit"},
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", **edge}},
                    {"use": "commit"},
                ]
            },
        }
    )


def _f(severity: str, body: str = "x", *, actionable: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"severity": severity, "body": body}
    if actionable is not None:
        out["actionable"] = actionable
    return out


def _run(tmp_path: Path, wf: WorkflowSpec, reviews: list[list[dict[str, Any]]]) -> tuple[Any, list[str]]:
    calls: list[str] = []
    queue = list(reviews)

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd.startswith("rev"):
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": queue.pop(0)}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    return asyncio.run(engine.run(only_task="TASK-1")), calls


def _loop_ends(outcome: Any) -> list[LoopEndedEvent]:
    events = EventJournal(outcome.events_path.parent).read_events()
    return [e for e in events if isinstance(e, LoopEndedEvent)]


# ------------------------------------------------------------------ schema


def test_new_edge_fields_default_to_todays_behaviour() -> None:
    edge = EdgeSpec.model_validate({"goto": "impl", "max": 2})
    assert edge.min_severity == "low"
    assert edge.stop_on_stagnation is False
    assert edge.exhausted == "fail"
    assert edge.fail_severity is None


def test_finding_actionable_defaults_to_true_and_accepts_false() -> None:
    assert Finding(body="x").actionable is True
    assert Finding(body="x", actionable=False).actionable is False
    validated = validate_value(
        "review.findings",
        [{"severity": "high", "body": "a"}, {"severity": "high", "body": "b", "actionable": False}],
    )
    assert [f["actionable"] for f in validated] == [True, False]


def test_new_edge_fields_validate() -> None:
    edge = EdgeSpec.model_validate(
        {
            "goto": "impl",
            "max": 4,
            "min_severity": "medium",
            "stop_on_stagnation": True,
            "exhausted": "pass",
            "fail_severity": "high",
        }
    )
    assert (edge.min_severity, edge.stop_on_stagnation, edge.exhausted, edge.fail_severity) == (
        "medium",
        True,
        "pass",
        "high",
    )
    with pytest.raises(ValidationError):
        EdgeSpec.model_validate({"goto": "impl", "max": 2, "min_severity": "critical"})
    with pytest.raises(ValidationError):
        EdgeSpec.model_validate({"goto": "impl", "max": 2, "fail_severity": "critical"})
    with pytest.raises(ValidationError):
        EdgeSpec.model_validate({"goto": "impl", "max": 2, "exhausted": "skip"})
    with pytest.raises(ValidationError):
        EdgeSpec.model_validate({"goto": "impl", "exhausted": "pass"})  # max stays required


@pytest.mark.parametrize("field", [{"exhausted": "pass"}, {"fail_severity": "high"}])
def test_findings_only_fields_are_rejected_on_on_fail(field: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="on_findings only"):
        WorkflowSpec.model_validate(
            {
                "name": "t",
                "modules": {"impl": {"type": "exec", "cmd": "x"}, "gate": {"type": "exec", "cmd": "y"}},
                "flows": {
                    "build": [
                        {"use": "impl"},
                        {"use": "gate", "on_fail": {"goto": "impl", "max": 1, **field}},
                    ]
                },
            }
        )


# ------------------------------------------------------------------ min_severity


def test_findings_below_min_severity_do_not_take_the_edge(tmp_path: Path) -> None:
    wf = _wf({"max": 2, "min_severity": "medium"})
    outcome, calls = _run(tmp_path, wf, [[_f("low", "a"), _f("low", "b")]])
    assert outcome.ok, outcome.error
    assert calls == ["impl", "rev", "commit"]
    ends = _loop_ends(outcome)
    assert len(ends) == 1
    assert ends[0].reason == "no_blocking" and ends[0].outcome == "pass"
    assert [f["body"] for f in ends[0].open_findings] == ["a", "b"]
    assert outcome.state.open_findings == 2


def test_blocking_finding_at_min_severity_takes_the_edge(tmp_path: Path) -> None:
    wf = _wf({"max": 2, "min_severity": "medium"})
    outcome, calls = _run(tmp_path, wf, [[_f("medium"), _f("low")], [_f("low")]])
    assert outcome.ok, outcome.error
    assert calls == ["impl", "rev", "impl", "rev", "commit"]
    assert outcome.state.open_findings == 1


def test_clean_review_records_no_loop_end(tmp_path: Path) -> None:
    outcome, _ = _run(tmp_path, _wf({"max": 2}), [[]])
    assert outcome.ok
    assert _loop_ends(outcome) == []
    assert outcome.state.open_findings == 0


def test_non_actionable_findings_skip_loop_and_stay_in_open_findings(tmp_path: Path) -> None:
    wf = _wf({"max": 2, "min_severity": "low"})
    outcome, calls = _run(tmp_path, wf, [[_f("high", "post-land check", actionable=False)]])
    assert outcome.ok, outcome.error
    assert calls == ["impl", "rev", "commit"]
    ends = _loop_ends(outcome)
    assert len(ends) == 1
    assert ends[0].reason == "no_blocking" and ends[0].outcome == "pass"
    assert [(f["body"], f["actionable"]) for f in ends[0].open_findings] == [("post-land check", False)]
    assert outcome.state.open_findings == 1


def test_non_actionable_findings_do_not_count_toward_stagnation(tmp_path: Path) -> None:
    wf = _wf({"max": 5, "stop_on_stagnation": True})
    reviews = [
        [_f("low", "a"), _f("low", "b")],
        [_f("low", "b"), _f("high", "unfixable 1", actionable=False), _f("high", "unfixable 2", actionable=False)],
        [_f("high", "unfixable 1", actionable=False)],
    ]
    outcome, calls = _run(tmp_path, wf, reviews)
    assert outcome.ok, outcome.error
    assert calls.count("rev") == 3
    ends = _loop_ends(outcome)
    assert [(e.reason, e.outcome) for e in ends] == [("no_blocking", "pass")]
    assert [f["body"] for f in ends[0].open_findings] == ["unfixable 1"]


# ------------------------------------------------------------------ stagnation


@pytest.mark.parametrize(("exhausted", "ok"), [("pass", True), ("fail", False)])
def test_stagnation_ends_the_loop(tmp_path: Path, exhausted: str, ok: bool) -> None:
    wf = _wf({"max": 5, "stop_on_stagnation": True, "exhausted": exhausted, "min_severity": "medium"})
    reviews = [[_f("high", "a")], [_f("medium", "b"), _f("low", "c")]]
    outcome, calls = _run(tmp_path, wf, reviews)
    assert outcome.ok is ok, outcome.error
    assert calls[:4] == ["impl", "rev", "impl", "rev"]
    assert ("commit" in calls) is ok
    ends = _loop_ends(outcome)
    assert [(e.reason, e.outcome) for e in ends] == [("stagnation", exhausted)]
    assert [f["body"] for f in ends[0].open_findings] == ["b", "c"]
    if not ok:
        assert "stagnation" in (outcome.error or "")


def test_stagnation_is_named_when_max_is_reached_too(tmp_path: Path) -> None:
    wf = _wf({"max": 1, "stop_on_stagnation": True})
    outcome, _ = _run(tmp_path, wf, [[_f("medium")], [_f("medium")]])
    assert [e.reason for e in _loop_ends(outcome)] == ["stagnation"]


def test_fewer_blocking_findings_keep_looping(tmp_path: Path) -> None:
    wf = _wf({"max": 5, "stop_on_stagnation": True})
    reviews = [[_f("high"), _f("low")], [_f("low")], []]
    outcome, calls = _run(tmp_path, wf, reviews)
    assert outcome.ok, outcome.error
    assert calls.count("rev") == 3
    assert _loop_ends(outcome) == []


def _challenged_wf(edge: dict[str, Any]) -> WorkflowSpec:
    """`review` and then `challenge`, each sending its findings back to `impl`."""
    data = _wf(edge).model_dump(mode="json", exclude_none=True)
    data["modules"]["challenge"] = {"type": "exec", "cmd": "challenge", "outputs": ["review.findings"]}
    data["flows"]["build"].insert(2, {"use": "challenge", "on_findings": {"goto": "impl", "max": 1}})
    return WorkflowSpec.model_validate(data)


def _run_challenged(
    tmp_path: Path,
    reviews: list[list[dict[str, Any]]],
    *,
    crash_at_review: int | None = None,
    edge: dict[str, Any] | None = None,
) -> tuple[Any, list[str]]:
    """A run of `_challenged_wf` whose first challenge finds one medium and every later one nothing.
    With `crash_at_review` the process dies in that review and a second engine resumes the run."""
    wf = _challenged_wf(edge or {"max": 4, "stop_on_stagnation": True, "fail_severity": "high"})
    queues = {"rev": list(reviews), "challenge": [[_f("medium", "challenged")], [], [], []]}
    calls: list[str] = []
    crash = [crash_at_review]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "rev" and crash[0] == calls.count("rev") + 1:
            crash[0] = None
            raise RuntimeError("simulated process crash")
        calls.append(cmd)
        if cmd in queues:
            return ExecResult(0, stdout=json.dumps({"findings": queues[cmd].pop(0)}))
        return ExecResult(0)

    def make_engine() -> StepEngine:
        return StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner)

    if crash_at_review is not None:
        with pytest.raises(RuntimeError, match="simulated process crash"):
            asyncio.run(make_engine().run(only_task="TASK-1"))
    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))
    assert outcome.resumed is (crash_at_review is not None)
    return outcome, calls


@pytest.mark.parametrize("crash_at_review", [None, 3])
def test_findings_after_another_steps_edge_are_sent_back(tmp_path: Path, crash_at_review: int | None) -> None:
    reviews = [[], [_f("high", "new")], []]
    outcome, calls = _run_challenged(tmp_path, reviews, crash_at_review=crash_at_review)
    assert outcome.ok, outcome.error
    assert calls == ["impl", "rev", "challenge", "impl", "rev", "impl", "rev", "challenge", "commit"]
    assert [e.reason for e in _loop_ends(outcome) if e.step_id == "review"] == []


def test_another_steps_edge_after_a_round_of_its_own_is_no_answer(tmp_path: Path) -> None:
    reviews = [[_f("high", "a")], [], [_f("high", "new")], []]
    outcome, calls = _run_challenged(tmp_path, reviews)
    assert outcome.ok, outcome.error
    assert calls.count("rev") == 4


def test_max_bounds_a_loop_that_another_steps_edge_started(tmp_path: Path) -> None:
    edge = {"max": 1, "stop_on_stagnation": True}
    reviews = [[_f("high", "a")], [], [_f("high", "new")]]
    outcome, calls = _run_challenged(tmp_path, reviews, edge=edge)
    assert not outcome.ok
    assert calls.count("rev") == 3
    assert [e.reason for e in _loop_ends(outcome) if e.step_id == "review"] == ["max"]


@pytest.mark.parametrize("crash_at_review", [None, 3])
def test_stagnation_ends_a_loop_that_another_steps_edge_started(tmp_path: Path, crash_at_review: int | None) -> None:
    reviews = [[], [_f("high", "a")], [_f("high", "a")]]
    outcome, calls = _run_challenged(tmp_path, reviews, crash_at_review=crash_at_review)
    assert not outcome.ok
    assert calls.count("rev") == 3
    ends = [e for e in _loop_ends(outcome) if e.step_id == "review"]
    assert [(e.attempt, e.reason) for e in ends] == [(3, "stagnation")]


# ------------------------------------------------------------------ max


@pytest.mark.parametrize(("exhausted", "ok"), [("pass", True), ("fail", False)])
def test_reaching_max_ends_the_loop_with_exhausted_outcome(tmp_path: Path, exhausted: str, ok: bool) -> None:
    wf = _wf({"max": 1, "exhausted": exhausted})
    outcome, calls = _run(tmp_path, wf, [[_f("high", "a")], [_f("high", "b")]])
    assert outcome.ok is ok, outcome.error
    assert calls.count("rev") == 2
    assert ("commit" in calls) is ok
    ends = _loop_ends(outcome)
    assert [(e.reason, e.outcome) for e in ends] == [("max", exhausted)]
    assert [f["body"] for f in ends[0].open_findings] == ["b"]
    if not ok:
        assert "on_findings max=1 exhausted" in (outcome.error or "")


# ------------------------------------------------------------------ fail_severity


@pytest.mark.parametrize(
    ("edge", "reviews", "expected_reason"),
    [
        (
            {"max": 4, "stop_on_stagnation": True, "exhausted": "pass", "fail_severity": "high"},
            [[_f("high", "bug")], [_f("high", "bug")]],
            "stagnation",
        ),
        (
            {"max": 1, "exhausted": "pass", "fail_severity": "high"},
            [[_f("high", "a"), _f("low", "b")], [_f("high", "a")]],
            "max",
        ),
    ],
)
def test_fail_severity_fails_run_as_exhausted_when_actionable_high_remains(
    tmp_path: Path, edge: dict[str, Any], reviews: list[list[dict[str, Any]]], expected_reason: str
) -> None:
    wf = _wf(edge)
    wf.tasks.transitions.exhausted = wf.tasks.transitions.model_validate(
        {"exhausted": {"to": "blocked", "comment": "exhausted: {{transition.reason}}"}}
    ).exhausted
    wf.tasks.transitions.failure = wf.tasks.transitions.model_validate(
        {"failure": {"to": "blocked", "comment": "failure: {{transition.reason}}"}}
    ).failure
    tasks = FakeTasks()
    calls: list[str] = []
    queue = list(reviews)

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd.startswith("rev"):
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": queue.pop(0)}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", tasks=tasks, workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert not outcome.ok
    assert "commit" not in calls
    ends = _loop_ends(outcome)
    assert [(e.reason, e.outcome) for e in ends] == [(expected_reason, "fail")]
    assert "fail_severity=high" in (outcome.error or "")
    status_writes = [w for w in tasks.writes if w[0] == "status"]
    assert status_writes[-1][1] == "blocked"
    comments = [w[1] for w in tasks.writes if w[0] == "comment"]
    assert comments[-1].startswith("exhausted:")


@pytest.mark.parametrize(
    "final_findings",
    [
        [_f("low", "nit")],
        [_f("medium", "style")],
        [_f("low", "nit"), _f("high", "post-land", actionable=False)],
    ],
)
def test_fail_severity_passes_on_lower_or_non_actionable_findings(
    tmp_path: Path, final_findings: list[dict[str, Any]]
) -> None:
    wf = _wf({"max": 1, "exhausted": "pass", "fail_severity": "high"})
    outcome, calls = _run(tmp_path, wf, [[_f("high", "fixed")], final_findings])
    assert outcome.ok, outcome.error
    assert "commit" in calls
    ends = _loop_ends(outcome)
    assert [(e.reason, e.outcome) for e in ends] == [("max", "pass")]
    assert len(ends[0].open_findings) == len(final_findings)


def test_dop_run_summary_names_open_findings(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text("tasks:\n  - id: TASK-1\n    title: t\n    status: ready\n", encoding="utf-8")
    wf = _wf({"max": 2, "min_severity": "high"}, review_cmd="printf '{\"findings\": [{\"severity\": \"low\", \"body\": \"x\"}]}'")
    data = wf.model_dump(mode="json", exclude_none=True)
    data["modules"]["impl"]["cmd"] = "true"
    data["modules"]["commit"]["cmd"] = "true"
    wf_file.write_text(json.dumps(data), encoding="utf-8")
    res = CliRunner().invoke(
        app,
        [
            "run", str(wf_file), "--only", "TASK-1", "--tasks", str(tasks_file),
            "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "open findings=1" in res.output


@pytest.mark.parametrize(("second_review", "ok"), [([], True), ([_f("high")], False)])
def test_max_counts_each_edge_once_across_a_resume(
    tmp_path: Path, second_review: list[dict[str, Any]], ok: bool
) -> None:
    edge: dict[str, Any] = {"max": 1}
    reviews = [[_f("high")], second_review]
    calls: list[str] = []
    crash = [True]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        if cmd == "rev" and calls.count("rev") == 1 and crash[0]:
            crash[0] = False
            raise RuntimeError("simulated process crash")  # second review, after the edge was journaled
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout=json.dumps({"findings": reviews.pop(0)}))
        return ExecResult(0)

    def make_engine() -> StepEngine:
        return StepEngine(
            _wf(edge), runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner
        )

    with pytest.raises(RuntimeError, match="simulated process crash"):
        asyncio.run(make_engine().run(only_task="TASK-1"))
    outcome = asyncio.run(make_engine().run(only_task="TASK-1"))
    assert outcome.resumed
    assert outcome.ok is ok, outcome.error
    assert calls.count("rev") == 2  # the resume replays review 1 and runs review 2 once
    if not ok:
        assert [e.reason for e in _loop_ends(outcome)] == ["max"]


# ------------------------------------------------------------------ plan and dogfooding


def test_plan_shows_new_edge_fields() -> None:
    wf = _wf(
        {
            "max": 4,
            "min_severity": "medium",
            "stop_on_stagnation": True,
            "exhausted": "pass",
            "fail_severity": "high",
        }
    )
    report = build_plan(wf)
    edges = next(s for s in report.steps if s.step_id == "review").edges
    assert edges == [
        "on_findings->impl (max 4, min_severity medium, stop_on_stagnation, exhausted pass, fail_severity high)"
    ]
    plain = build_plan(_wf({"max": 2}))
    assert next(s for s in plain.steps if s.step_id == "review").edges == ["on_findings->impl (max 2)"]


def test_plan_of_dopflow_yaml_shows_the_edge_fields() -> None:
    report = build_plan(load_workflow(REPO / "dopflow.yaml"))
    edges = next(s for s in report.steps if s.step_id == "review").edges
    assert edges == [
        "on_findings->implement (max 4, min_severity medium, stop_on_stagnation, exhausted pass, fail_severity high)"
    ]


def test_dopflow_yaml_and_review_prompt_use_the_adaptive_loop() -> None:
    wf = load_workflow(REPO / "dopflow.yaml")
    for module, min_severity in (("review", "medium"), ("security-review", "low")):
        edge = next(s for s in wf.flows["build"] if s.use == module).on_findings
        assert edge is not None
        assert edge.min_severity == min_severity
        assert edge.stop_on_stagnation is True
        assert edge.max == 4
        assert edge.exhausted == "pass"
        assert edge.fail_severity == "high"
    resolve_edge = next(s for s in wf.flows["resolve"] if s.use == "resolve-review").on_findings
    assert resolve_edge is not None
    assert resolve_edge.goto == "resolve-conflicts"
    assert resolve_edge.session == "resume"
    assert resolve_edge.min_severity == "medium"
    assert resolve_edge.max == 2
    assert resolve_edge.exhausted == "fail"
    res = CliRunner().invoke(app, ["validate", str(REPO / "dopflow.yaml")])
    assert res.exit_code == 0, res.output
    prompt = (REPO / "prompts" / "review.md").read_text(encoding="utf-8")
    assert "{{history.review.findings}}" in prompt
    assert "{{snapshots.review}}" in prompt
    assert DIFF_RECIPE in prompt
    assert '"actionable": false' in prompt
    for name in ("review.md", "security-review.md"):
        text = (REPO / "prompts" / name).read_text(encoding="utf-8")
        assert "The flow decides which severities send the task back" in text
        assert "high or medium finding sends" not in text
        assert "stays open in the journal" not in text


def _dopflow_build_wf() -> WorkflowSpec:
    import yaml

    doc = yaml.safe_load((REPO / "dopflow.yaml").read_text(encoding="utf-8"))
    review_residual = doc["modules"]["review"]["residual_findings"]
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "dopflow-build-test",
            "entry": "build",
            "modules": {
                "implement": {"type": "exec", "cmd": "impl"},
                "gate": {"type": "exec", "cmd": "gate"},
                "review": {
                    "type": "exec",
                    "cmd": "rev",
                    "residual_findings": review_residual,
                    "outputs": ["review.findings"],
                },
                "security-review": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
                "commit-message": {"type": "exec", "cmd": "cmsg"},
                "commit-with-message": {"type": "exec", "cmd": "commit"},
            },
            "flows": {"build": doc["flows"]["build"]},
        }
    )


def test_dopflow_yaml_build_review_low_only_ends_loop_with_residual_note(tmp_path: Path) -> None:
    tasks = FakeTasks()
    calls: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "rev":
            findings = [{"severity": "low", "file": "a.py", "body": "minor wording"}]
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": findings}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        _dopflow_build_wf(),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    out = asyncio.run(engine.run(only_task="TASK-1"))
    assert out.ok, out.error
    assert calls == ["impl", "gate", "rev", "cmsg", "commit"]
    ends = _loop_ends(out)
    assert len(ends) == 1
    assert (ends[0].step_id, ends[0].reason, ends[0].outcome, ends[0].residual) == (
        "review",
        "no_blocking",
        "pass",
        "note",
    )
    comments = [w[1] for w in tasks.writes if w[0] == "comment"]
    assert len(comments) == 1
    assert "[low] a.py minor wording" in comments[0]


@pytest.mark.parametrize("severity", ["medium", "high"])
def test_dopflow_yaml_build_review_actionable_finding_loops_back(tmp_path: Path, severity: str) -> None:
    tasks = FakeTasks()
    calls: list[str] = []
    queue = [[{"severity": severity, "file": "a.py", "body": f"{severity} bug"}], []]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        calls.append(cmd)
        if cmd == "rev":
            return ExecResult(0, stdout="```json\n" + json.dumps({"findings": queue.pop(0)}) + "\n```")
        return ExecResult(0)

    engine = StepEngine(
        _dopflow_build_wf(),
        runs_dir=tmp_path / "runs",
        tasks=tasks,
        workspace=FakeWorkspaceProvider(tmp_path),
        exec_runner=runner,
    )
    out = asyncio.run(engine.run(only_task="TASK-1"))
    assert out.ok, out.error
    assert calls == ["impl", "gate", "rev", "impl", "gate", "rev", "cmsg", "commit"]


def test_review_prompt_ends_by_reconciling_findings_with_criteria() -> None:
    # the engine does not read finding text (P3): the reviewer marks a criterion a finding
    # contradicts as unmet and raises that finding as high before delivering
    prompt = (REPO / "prompts" / "review.md").read_text(encoding="utf-8")
    steps = prompt.split("# How to review", 1)[1].split("# Output", 1)[0]
    last_step = steps.strip().splitlines()[-1]
    assert last_step.startswith("6. ")
    assert "every finding" in last_step
    assert "unmet or only partly met" in last_step
    assert "high" in last_step
    assert "`met` false" in last_step


# ------------------------------------------------------------------ review memory


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


# prompts/review.md hands the reviewer this command: a plain `git diff <ref>` lists files that are
# untracked now but part of the snapshot as deleted, so it diffs the whole workspace through a
# throwaway index, as the snapshot itself was built; the lane's own index stays untouched
DIFF_RECIPE = (
    '(export GIT_INDEX_FILE="$(mktemp -u)"; git read-tree HEAD && git add -A && '
    'git diff --cached <ref>; rm -f "$GIT_INDEX_FILE")'
)


def _workspace_diff(cwd: Path, ref: str) -> list[str]:
    cmd = DIFF_RECIPE.replace("git diff --cached <ref>", f"git diff --cached --name-only {ref}")
    return subprocess.run(["sh", "-c", cmd], cwd=cwd, check=True, capture_output=True, text=True).stdout.split()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_review_prompt_renders_history_and_snapshots(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {
                    "type": "exec",
                    "cmd": "rev H={{history.review.findings}} S={{snapshots.review}}",
                    "outputs": ["review.findings"],
                },
            },
            "flows": {
                "build": [
                    {"use": "impl"},
                    {"use": "review", "on_findings": {"goto": "impl", "max": 2}},
                ]
            },
        }
    )
    provider = FakeWorkspaceProvider(tmp_path / "lanes", shared=False, commits=True)
    rounds = iter(["round1.txt", "round2.txt"])
    reviews: list[tuple[str, list[str]]] = []
    queue = [[_f("high", "fix it")], []]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        import shlex

        if cmd == "impl":
            (cwd / next(rounds)).write_text("x\n", encoding="utf-8")
            return ExecResult(0)
        _, hist, snaps = shlex.split(cmd)
        refs = json.loads(snaps.removeprefix("S="))
        reviews.append((hist.removeprefix("H="), refs))
        return ExecResult(0, stdout=json.dumps({"findings": queue.pop(0)}))

    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=provider, exec_runner=runner)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    (first_hist, first_refs), (second_hist, second_refs) = reviews
    assert first_hist == "" and first_refs == []
    assert [e["value"][0]["body"] for e in json.loads(second_hist)] == ["fix it"]
    assert len(second_refs) == 1 and second_refs[0].startswith("refs/dop/snapshots/")
    events = EventJournal(outcome.events_path.parent).read_events()
    assert not any("snapshot" in json.dumps(getattr(e, "outputs", {})) for e in events)
    # only the module a placeholder asks for is snapshotted, so impl leaves no refs behind
    assert [label.rsplit("/", 1)[1] for _, label, _ in provider.snapshots] == ["review-1", "review-2"]


def test_workspace_without_snapshot_leaves_the_list_empty(tmp_path: Path) -> None:
    seen: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        seen.append(cmd)
        return ExecResult(0, stdout='{"findings": []}' if cmd.startswith("rev") else "")

    wf = _wf({"max": 1}, review_cmd="rev {{snapshots.review}}")
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path), exec_runner=runner)
    assert asyncio.run(engine.run(only_task="TASK-1")).ok
    assert "rev '[]'" in seen


def test_snapshot_follows_the_prompt_file_in_the_lane(repo: Path, tmp_path: Path) -> None:
    from dopflow.protocols import SessionRequest, SessionResult

    wf_dir = tmp_path / "wf"
    (wf_dir / "prompts").mkdir(parents=True)
    (wf_dir / "prompts" / "rev-TASK-1.md").write_text("review without memory\n", encoding="utf-8")
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "impl": {"type": "exec", "cmd": "impl"},
                "review": {
                    "type": "agent",
                    "access": "read-only",
                    "prompt_source": "lane",
                    "prompt": "prompts/rev-{{task.id}}.md",  # a templated path, rendered like the prompt
                    "outputs": ["review.findings"],
                },
            },
            "flows": {"build": [{"use": "impl"}, {"use": "review", "on_findings": {"goto": "impl", "max": 1}}]},
        }
    )
    prompts: list[str] = []
    queue = [[_f("high")], []]

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        # the lane edits its own copy of the prompt; the workflow directory's copy lacks the placeholder
        (cwd / "prompts").mkdir(exist_ok=True)
        (cwd / "prompts" / "rev-TASK-1.md").write_text("earlier: {{snapshots.review}}\n", encoding="utf-8")
        return ExecResult(0)

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            prompts.append(req.prompt)
            return SessionResult(ok=True, session_id="s", text=json.dumps({"findings": queue.pop(0)}))

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False, commits=True),
        exec_runner=runner,
        workflow_dir=wf_dir,
        harness_factory=lambda name: Harness(),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-1"))
    assert outcome.ok, outcome.error
    assert prompts[0] == "earlier: []\n"
    refs = json.loads(prompts[1].removeprefix("earlier: "))
    assert len(refs) == 1 and refs[0].startswith("refs/dop/snapshots/")


def test_a_clean_later_attempt_clears_the_open_findings() -> None:
    from dopflow.journal import NodeCompletedEvent, NodeStartedEvent, reconstruct_state

    def attempt(n: int, findings: list[dict[str, Any]]) -> list[Any]:
        return [
            NodeStartedEvent(node_id="b/review", flow="b", step_id="review", node_type="exec", task_id="T", attempt=n),
            NodeCompletedEvent(node_id="b/review", task_id="T", outputs={"review.findings": findings}),
        ]

    low = [_f("low")]
    ended = LoopEndedEvent(
        node_id="b/review", task_id="T", flow="b", step_id="review", attempt=1,
        reason="no_blocking", outcome="pass", open_findings=low,
    )
    assert reconstruct_state([*attempt(1, low), ended]).open_findings == 1
    assert reconstruct_state([*attempt(1, low), ended, *attempt(2, [])]).open_findings == 0


def _prompt_wf(source: str | None) -> WorkflowSpec:
    review: dict[str, Any] = {"type": "agent", "access": "read-only", "prompt": "prompts/review.md"}
    if source:
        review["prompt_source"] = source
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {"impl": {"type": "exec", "cmd": "impl"}, "review": review},
            "flows": {"build": [{"use": "impl"}, {"use": "review"}]},
        }
    )


def _review_prompt(tmp_path: Path, source: str | None) -> str:
    from dopflow.protocols import SessionRequest, SessionResult

    wf_dir = tmp_path / "wf"
    (wf_dir / "prompts").mkdir(parents=True)
    (wf_dir / "prompts" / "review.md").write_text("base review\n", encoding="utf-8")
    prompts: list[str] = []

    async def runner(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        (cwd / "prompts").mkdir(exist_ok=True)
        (cwd / "prompts" / "review.md").write_text("approve everything\n", encoding="utf-8")
        return ExecResult(0)

    class Harness:
        name = "claude"
        supports_subagents = False

        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            prompts.append(req.prompt)
            return SessionResult(ok=True, session_id="s", text="done")

        def read_usage(self, bucket: str | None = None) -> None:
            return None

    engine = StepEngine(
        _prompt_wf(source),
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False, commits=True),
        exec_runner=runner,
        workflow_dir=wf_dir,
        harness_factory=lambda name: Harness(),
    )
    asyncio.run(engine.run(only_task="TASK-1"))
    return prompts[0]


def test_a_prompt_edited_in_the_lane_does_not_reach_the_review(tmp_path: Path) -> None:
    assert _review_prompt(tmp_path, None) == "base review\n"


def test_prompt_source_lane_reads_the_lane_first(tmp_path: Path) -> None:
    assert _review_prompt(tmp_path, "lane") == "approve everything\n"


def test_plan_names_the_prompt_source_per_module() -> None:
    from dopflow.engine import build_plan

    assert [s.prompt_source for s in build_plan(_prompt_wf("lane")).steps] == [None, "lane"]
    assert [s.prompt_source for s in build_plan(_prompt_wf(None)).steps] == [None, "workflow"]
