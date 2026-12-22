"""A single task is `task` in templates, `requires:` and route keys; the older names `unit` and
`leaf` keep working with one deprecation warning per run."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from tracked_files import tracked
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.engine import StepEngine, parse_requires, render_template
from dopflow.journal import EventJournal, parse_event
from dopflow.protocols import RouteRequest, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import PolicySpec, WorkflowSpec, load_policy, load_workflow
from dopflow.validation import validate_workflow

REPO = Path(__file__).resolve().parents[1]
# Shipped files are the ones git tracks: a checkout may hold the operator's own, git-ignored
# files next to them, and those are not ours to rename.
CHECKED = tracked("dopflow.yaml", "prompts/*.md", "examples", "tests/fixtures")


class _Harness:
    name = "claude"
    supports_subagents = False

    def __init__(self, calls: list[SessionRequest]) -> None:
        self.calls = calls

    async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
        self.calls.append(req)
        return SessionResult(ok=True, session_id=f"s{len(self.calls)}", text="done")

    def read_usage(self, bucket: str | None = None) -> None:
        return None


def _policy(routes: dict[str, list[str]], **extra: Any) -> PolicySpec:
    return PolicySpec.model_validate(
        {"accounts": {"seat-a": {"harness": "claude"}, "seat-b": {"harness": "claude"}}, "routes": routes, **extra}
    )


def _run(
    tmp_path: Path, modules: dict[str, Any], *, policy: PolicySpec | None = None, steps: int = 1
) -> tuple[list[SessionRequest], list[dict[str, Any]]]:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": modules,
            "flows": {"build": [{"use": name} for name in modules]},
        }
    )
    calls: list[SessionRequest] = []
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        router=PolicyRouter(policy) if policy is not None else None,
        workflow_dir=tmp_path,
        harness_factory=lambda name: _Harness(calls),
    )
    outcome = asyncio.run(engine.run(only_task="TASK-7"))
    assert outcome.ok, outcome.error
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    return calls, events


def _deprecations(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["event"] == "deprecated_term"]


# ------------------------------------------------------------------ #1 templates


def test_templates_render_task() -> None:
    ctx = {"task": {"id": "TASK-7", "title": "Do it"}}
    assert render_template("{{task.id}}: {{task.title}}", ctx) == "TASK-7: Do it"


def test_a_prompt_using_task_renders_without_a_warning(tmp_path: Path) -> None:
    calls, events = _run(tmp_path, {"impl": {"type": "agent", "prompt": "Implement {{task.id}}"}})
    assert calls[0].prompt.startswith("Implement TASK-7")
    assert _deprecations(events) == []


def test_a_prompt_using_unit_still_renders_and_the_run_warns_once_naming_task(tmp_path: Path) -> None:
    modules = {
        "impl": {"type": "agent", "prompt": "Implement {{unit.id}}: {{unit.title}}"},
        "again": {"type": "agent", "prompt": "Again {{unit.title}}", "session": "fresh"},
        "leafy": {"type": "agent", "prompt": "Leaf {{leaf.id}}", "session": "fresh"},
    }
    calls, events = _run(tmp_path, modules)
    assert calls[0].prompt.startswith("Implement TASK-7: TASK-7")
    assert calls[1].prompt.startswith("Again TASK-7")
    assert calls[2].prompt.startswith("Leaf TASK-7")
    warned = _deprecations(events)
    assert [(e["old"], e["new"]) for e in warned] == [("{{unit.*}}", "{{task.*}}"), ("{{leaf.*}}", "{{task.*}}")]


def test_a_when_condition_on_unit_still_holds_and_warns(tmp_path: Path) -> None:
    wf_modules = {"impl": {"type": "agent", "prompt": "x"}}
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": wf_modules,
            "flows": {"build": [{"use": "impl", "when": "unit.title == 'TASK-7'"}]},
        }
    )
    calls: list[SessionRequest] = []
    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, harness_factory=lambda n: _Harness(calls))
    outcome = asyncio.run(engine.run(only_task="TASK-7"))
    events = [json.loads(line) for line in outcome.events_path.read_text().splitlines()]
    assert len(calls) == 1
    assert [e["old"] for e in _deprecations(events)] == ["{{unit.*}}"]


def test_a_resumed_run_does_not_warn_again(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "run")
    journal.note_deprecated("{{unit.*}}", "{{task.*}}", "a template")
    again = EventJournal(tmp_path / "run")  # a resume reads the journal anew
    again.note_deprecated("{{unit.*}}", "{{task.*}}", "a template")
    assert [type(e).__name__ for e in again.read_events()] == ["DeprecatedTermEvent"]


def test_dop_run_prints_the_warning_without_log(tmp_path: Path) -> None:
    (tmp_path / "wf.yaml").write_text(
        "version: 1\nname: t\nentry: build\n"
        "modules:\n  hello:\n    type: exec\n    cmd: \"echo {{unit.title}}\"\n"
        "flows:\n  build:\n    - use: hello\n",
        encoding="utf-8",
    )
    (tmp_path / "policy.yaml").write_text(
        'accounts:\n  seat-a: {harness: claude}\nroutes:\n  "unit:standard": [seat-a]\n', encoding="utf-8"
    )
    res = CliRunner().invoke(
        app,
        ["run", str(tmp_path / "wf.yaml"), "--only", "TASK-7", "--runs-dir", str(tmp_path / "runs"),
         "--policy", str(tmp_path / "policy.yaml"), "--repo", str(tmp_path)],
        env={"COLUMNS": "300"},
    )
    assert res.exit_code == 0, res.output
    assert res.output.count("{{unit.*}} is deprecated, use {{task.*}}") == 1
    assert "route key unit:standard is deprecated, use task:standard" in res.output


# ------------------------------------------------------------------ #2 routes


def test_requires_names_the_task_kind() -> None:
    ctx = {"task": {"tier": "reasoning"}}
    assert parse_requires("llm(task:{{task.tier}})", ctx) == ("task", "reasoning")
    assert parse_requires(None, ctx, default_tier="standard") == ("task", "standard")
    warned: list[bool] = []
    assert parse_requires("llm(unit:mechanical)", ctx, on_deprecated=lambda: warned.append(True)) == (
        "task",
        "mechanical",
    )
    assert warned == [True]


def test_task_route_keys_route() -> None:
    router = PolicyRouter(_policy({"task:reasoning": ["seat-b"], "task": ["seat-a"]}))
    assert router.candidates_for(RouteRequest(kind="task", tier="reasoning")) == ["seat-b"]
    assert router.candidates_for(RouteRequest(kind="task", tier="other")) == ["seat-a"]
    assert router.spec.deprecated_terms == []


def test_unit_route_keys_still_route_and_are_named_deprecated() -> None:
    spec = _policy(
        {"unit:reasoning": ["seat-b"], "unit": ["seat-a"]},
        experiments={
            "e": {
                "applies_to": "unit:standard",
                "assign_by": "hash(unit.id)",
                "arms": {"a": {"account": "seat-a"}, "b": {"account": "seat-b"}},
            }
        },
    )
    router = PolicyRouter(spec)
    assert router.candidates_for(RouteRequest(kind="task", tier="reasoning")) == ["seat-b"]
    assert router.candidates_for(RouteRequest(kind="task")) == ["seat-a"]
    assert router.experiment_for(RouteRequest(kind="task", tier="standard", task_id="T")) is not None
    olds = [old for old, _, _ in spec.deprecated_terms]
    assert olds == ["route key unit:reasoning", "route key unit", "applies_to: unit:standard", "assign_by: hash(unit.id)"]


def test_a_run_routes_by_unit_keys_and_warns_once(tmp_path: Path) -> None:
    modules = {
        "impl": {"type": "agent", "prompt": "x", "requires": "llm(unit:{{task.tier}})"},
        "again": {"type": "agent", "prompt": "y", "requires": "llm(unit:reasoning)", "session": "fresh"},
    }
    _, events = _run(tmp_path, modules, policy=_policy({"unit:reasoning": ["seat-b"], "unit": ["seat-a"]}))
    started = [e for e in events if e["event"] == "node_started"]
    assert [e["account"] for e in started] == ["seat-a", "seat-b"]
    warned = [(e["old"], e["new"]) for e in _deprecations(events)]
    assert warned.count(("llm(unit:…)", "llm(task:…)")) == 1
    assert ("route key unit:reasoning", "task:reasoning") in warned
    assert ("route key unit", "task") in warned


def test_the_policy_file_is_never_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    text = 'accounts:\n  seat-a: {harness: claude}\nroutes:\n  "unit:standard": [seat-a]\n  task: [seat-a]\n'
    path.write_text(text, encoding="utf-8")
    before = path.stat().st_mtime_ns
    spec = load_policy(path)
    _run(tmp_path, {"impl": {"type": "agent", "prompt": "x"}}, policy=spec)
    assert "task:standard" in spec.routes
    assert path.read_text(encoding="utf-8") == text and path.stat().st_mtime_ns == before


# ------------------------------------------------------------------ #3 names


def test_older_journals_read_unit_ids_as_task_ids() -> None:
    ev = parse_event({"event": "node_started", "node_id": "build/a", "flow": "build", "step_id": "a",
                      "node_type": "agent", "unit_id": "T-1", "attempt": 1})
    assert ev.task_id == "T-1"  # type: ignore[union-attr]
    run = parse_event({"event": "run_started", "run_id": "r", "workflow": "w", "entry": "e", "only_unit": "T-1"})
    assert run.only_task == "T-1"  # type: ignore[union-attr]


def test_shipped_files_name_a_single_task_task() -> None:
    old = re.compile(r"\{\{\s*(unit\.(?!details\b)|leaf\.)|llm\(unit|\bunit:(mechanical|standard|reasoning)|hash\(unit\.id\)"
                     r"|\"(unit_id|only_unit)\"|has_fix_leaves|\bleaf\b")
    hits = [f"{p.relative_to(REPO)}: {m.group(0)}" for p in CHECKED for m in old.finditer(p.read_text(encoding="utf-8"))]
    assert hits == []


def test_a_session_gets_the_task_id_as_dop_task_id(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, {"impl": {"type": "agent", "prompt": "x"}})
    assert calls[0].env["DOP_TASK_ID"] == "TASK-7"
    assert calls[0].env["DOP_UNIT_ID"] == "TASK-7"  # the deprecated name, for commands written against it


def _fix_loop(tmp_path: Path, key: str, gate: str) -> tuple[list[SessionRequest], list[dict[str, Any]]]:
    """A review that reports fix tasks under `key`, and a fix step gated by `when: <gate>`."""
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "review": {"type": "agent", "prompt": "review", "outputs": [key]},
                "fix": {"type": "agent", "prompt": "fix", "session": "fresh"},
            },
            "flows": {"build": [{"use": "review"}, {"use": "fix", "when": gate}]},
        }
    )
    calls: list[SessionRequest] = []

    class Reviewer(_Harness):
        async def run(self, req: SessionRequest, *, on_event: Any = None) -> SessionResult:
            calls.append(req)
            return SessionResult(ok=True, session_id=f"s{len(calls)}", text=f'```json\n{{"{key}": true}}\n```')

    engine = StepEngine(wf, runs_dir=tmp_path / "runs", workflow_dir=tmp_path, harness_factory=lambda n: Reviewer(calls))
    outcome = asyncio.run(engine.run(only_task="TASK-7"))
    assert outcome.ok, outcome.error
    return calls, [json.loads(line) for line in outcome.events_path.read_text().splitlines()]


def test_has_fix_tasks_gates_a_step_without_a_warning(tmp_path: Path) -> None:
    calls, events = _fix_loop(tmp_path, "review.has_fix_tasks", "review.has_fix_tasks")
    assert len(calls) == 2 and _deprecations(events) == []


def test_has_fix_leaves_still_gates_a_step_and_warns_once(tmp_path: Path) -> None:
    calls, events = _fix_loop(tmp_path, "review.has_fix_leaves", "review.has_fix_leaves")
    assert len(calls) == 2
    assert [(e["old"], e["new"]) for e in _deprecations(events)] == [("review.has_fix_leaves", "review.has_fix_tasks")]


def test_has_fix_leaves_declared_reads_as_has_fix_tasks(tmp_path: Path) -> None:
    calls, _ = _fix_loop(tmp_path, "review.has_fix_leaves", "review.has_fix_tasks")
    assert len(calls) == 2


def test_validate_names_the_new_key_for_has_fix_leaves(tmp_path: Path) -> None:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {
                "review": {"type": "agent", "prompt": "review", "outputs": ["review.has_fix_leaves"]},
                "fix": {"type": "agent", "prompt": "fix"},
            },
            "flows": {"build": [{"use": "review"}, {"use": "fix", "when": "review.has_fix_leaves"}]},
        }
    )
    report = validate_workflow(wf, tmp_path)
    assert report.errors == []
    assert report.warnings == [
        ("module 'review' declares output 'review.has_fix_leaves', which is deprecated; declare "
        "'review.has_fix_tasks' instead")
    ]


def test_example_experiment_arms_name_a_flow_of_the_example_workflow() -> None:
    wf = load_workflow(REPO / "examples" / "build.yaml")
    policy = load_policy(REPO / "examples" / "policy.yaml")
    flows = {arm.flow for exp in policy.experiments.values() for arm in exp.arms.values()}
    assert flows and flows <= set(wf.flows)
