"""Spike: CEL as the one language for dopflow's rules, prototyped through `cel-expr-python`.

The prototype covers the four places dopflow evaluates a rule: canonical status, intake, transition
criteria and step `when:` conditions. It lives here, beside its tests, and not under `src/`:
ADR-0006 is proposed, and the core takes no dependency before it is decided.
`docs/spikes/rule-language.md` holds the assessment of every candidate.

Every rule is checked when it is built, against typed variables: the `Task` model's fields, the
board's status and labels, the run's facts, and each declared output typed by its schema. A rule
that does not check raises `RuleError` with CEL's line, column and caret, which is the error
`dop validate` would show.
"""

from __future__ import annotations

import re
import types
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

import pytest
from cel_expr_python import cel

from dopflow.engine.context import (
    DEPRECATED_CONTEXT_NAMES,
    UnproducedOutput,
    _lane_context,
    _lookup,
    _task_context,
)
from dopflow.outputs import DEPRECATED_OUTPUTS, output_schema
from dopflow.protocols import CanonicalStatus, ChecklistItem, Task, Workspace
from dopflow.rules import BuiltinRules, IntakeConfig, Unit, select_tasks
from dopflow.schema import ENGINE_DEFINED_OUTPUTS, WorkflowSpec, load_workflow

ROOT = Path(__file__).resolve().parent.parent
T = cel.Type


# ------------------------------------------------------------------ prototype


class RuleError(ValueError):
    """A rule that does not check against its variables, or fails while it is evaluated."""


def _cel_type(annotation: Any) -> Any:
    """The CEL type of a `Task` field's annotation; anything nullable or open reads as `dyn`."""
    origin = get_origin(annotation)
    if annotation is str or origin is Literal:
        return T.STRING
    if annotation is bool:
        return T.BOOL
    if annotation is int:
        return T.INT
    if origin is list:
        (item,) = get_args(annotation)
        if isinstance(item, type) and issubclass(item, ChecklistItem):
            return T.List(T.Map(T.STRING, T.DYN))
        return T.List(_cel_type(item))
    if origin is dict:
        return T.Map(T.STRING, T.DYN)
    if origin in (Union, types.UnionType):
        return T.DYN
    if get_origin(getattr(annotation, "__value__", None)) is Literal:
        return T.STRING
    return T.DYN


TASK_VARIABLES: dict[str, Any] = {
    f"task.{name}": _cel_type(field.annotation) for name, field in Task.model_fields.items()
}
"""Every field of the canonical `Task`, typed: a new field is a new variable with no rule code."""


def _schema_type(schema: Mapping[str, Any]) -> Any:
    """The CEL type of a declared output's JSON schema; an untyped output reads as `dyn`."""
    kind = schema.get("type")
    if kind == "string":
        return T.STRING
    if kind == "boolean":
        return T.BOOL
    if kind == "integer":
        return T.INT
    if kind == "array":
        return T.List(T.Map(T.STRING, T.DYN))
    if kind == "object":
        return T.Map(T.STRING, T.DYN)
    return T.DYN


def output_variables(declared: Collection[str]) -> dict[str, Any]:
    """Each declared output under its key, typed by `output_schema`, and its `history.<key>`."""
    variables: dict[str, Any] = {}
    for key in declared:
        variables[key] = _schema_type(output_schema(key))
        variables[f"history.{key}"] = T.List(T.Map(T.STRING, T.DYN))
    return variables


WHEN_VARIABLES: dict[str, Any] = {
    "milestone": T.STRING,
    "run.id": T.STRING,
    "run.fresh": T.BOOL,
    "run.dir": T.STRING,
    "runs.dir": T.STRING,
    "failure.node": T.STRING,
    "failure.error": T.STRING,
    "failure.quoted": T.STRING,
    "diff.touches_tests": T.BOOL,
    "diff.files": T.DYN,
    "diff.lines": T.DYN,
    "base.ref": T.STRING,
    "base.dir": T.STRING,
    "lane.branch": T.STRING,
    "unit.id": T.STRING,
    "unit.tasks": T.List(T.STRING),
    "wave.id": T.STRING,
    "wave.units": T.List(T.STRING),
}
"""The engine's own sections a `when:` reads besides `task`, `snapshots` and the declared outputs:
every name the engine's `when:` context offers today. `attempt.*` is not among them: the engine
builds a `when:` context without an attempt, so it is a template-only name."""

NOT_RULE_VARIABLES = (*DEPRECATED_CONTEXT_NAMES, *DEPRECATED_OUTPUTS)
"""Names today's `when:` context offers that a rule does not: the deprecated context aliases
(`leaf.*`, and `unit.*` other than `unit.id` and `unit.tasks`, which read the pass's task) and the
deprecated output names; `dop validate` names their replacement."""


def snapshot_variables(modules: Collection[str]) -> dict[str, Any]:
    """`snapshots.<module>` for every module of the workflow: the module's recorded snapshots."""
    return {f"snapshots.{m}": T.List(T.STRING) for m in modules}

BOARD_VARIABLES: dict[str, Any] = {
    "board.status": T.STRING,
    "board.labels": T.List(T.STRING),
    "board.mapped": T.STRING,
}
"""What a canonical status rule reads: the board's own status and labels, and the canonical status
the provider's status map gives (`todo` when it maps none)."""

TRANSITION_VARIABLES: dict[str, Any] = {
    "run.event": T.STRING,
    "run.landed": T.BOOL,
}
"""What a transition criterion reads besides `task` and the declared outputs."""

_UNBOUND = re.compile(r'No value with name "([^"]+)" found')
_STATUS_CODE = re.compile(r"^[A-Z_]+: |\s*\[[A-Z_]+\]$")


def _message(text: str, where: str) -> str:
    """CEL's message with its status code stripped and `<input>` named after the rule."""
    return _STATUS_CODE.sub("", text.strip()).replace("<input>", where)


class Rule:
    """One CEL expression, checked against `variables` when it is built, giving a bool."""

    def __init__(self, source: str, variables: Mapping[str, Any], *, where: str) -> None:
        self.source = source
        self.where = where
        env = cel.NewEnv(variables=dict(variables))
        try:
            self._expr = env.compile(source)
        except RuntimeError as exc:
            raise RuleError(_message(str(exc), where)) from None
        result = self._expr.return_type()
        if result not in (T.BOOL, T.DYN):
            raise RuleError(f"{where}: `{source}` gives {result.name().lower()}, a rule gives bool")

    def __call__(self, data: Mapping[str, Any]) -> bool:
        """The rule's value over `data`, keyed by variable name. A variable missing from `data`
        raises `UnproducedOutput`: a declared output no node has produced yet (P3)."""
        try:
            value = self._expr.eval(data=data)
        except RuntimeError as exc:
            raise RuleError(f"{self.where}: `{self.source}`: {_message(str(exc), self.where)}") from None
        if value.type() == T.ERROR:
            text = str(value.value())
            if unbound := _UNBOUND.search(text):
                raise UnproducedOutput(unbound.group(1))
            raise RuleError(f"{self.where}: `{self.source}`: {_message(text, self.where)}")
        result = value.plain_value()
        if not isinstance(result, bool):
            raise RuleError(f"{self.where}: `{self.source}` gave {result!r}, a rule gives bool")
        return result


def task_data(task: Task) -> dict[str, Any]:
    return {f"task.{name}": value for name, value in task.model_dump().items()}


class CelRules:
    """`dopflow.rules.Rules` with canonical status and intake written as CEL rules; unit and start
    rules stay `BuiltinRules`.

    `status` is an ordered list of `(canonical status, rule)`; the first rule that holds decides, and
    without one the provider's status map does. `intake` is a list of rules a task must all meet;
    the reason a task is skipped names the first it fails."""

    def __init__(
        self,
        *,
        status: Sequence[tuple[CanonicalStatus, str]] = (),
        intake: Sequence[str] = ('task.status == "ready"',),
        builtin: BuiltinRules | None = None,
    ) -> None:
        self.status_rules = [
            (to, Rule(src, BOARD_VARIABLES, where=f"status[{i}]")) for i, (to, src) in enumerate(status)
        ]
        self.intake_rules = [Rule(src, TASK_VARIABLES, where=f"intake[{i}]") for i, src in enumerate(intake)]
        self.builtin = builtin or BuiltinRules()

    def canonical_status(
        self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str]
    ) -> CanonicalStatus:
        reverse = {board.lower(): canonical for canonical, board in status_map.items()}
        mapped: CanonicalStatus = reverse.get(board_status.lower(), "todo")  # type: ignore[assignment]
        data = {"board.status": board_status, "board.labels": list(labels), "board.mapped": mapped}
        return next((to for to, rule in self.status_rules if rule(data)), mapped)

    def intake(self, task: Task) -> str | None:
        data = task_data(task)
        failed = next((rule for rule in self.intake_rules if not rule(data)), None)
        return None if failed is None else f"intake rule `{failed.source}` does not hold"

    def units(self, tasks: Sequence[Task]) -> list[Unit]:
        return self.builtin.units(tasks)

    def start(
        self,
        task: Task,
        board: Sequence[Task],
        running: Sequence[Task],
        *,
        provider: object | None = None,
        would_start: Collection[str] | None = None,
    ) -> str | None:
        return self.builtin.start(task, board, running, provider=provider, would_start=would_start)  # type: ignore[arg-type]


class CelTransitions:
    """Transition criteria: per run event an ordered list of `(canonical status, rule)`; the first
    rule that holds names the status the task moves to, and none leaves the task where it is."""

    def __init__(
        self, events: Mapping[str, Sequence[tuple[CanonicalStatus, str]]], declared: Collection[str] = ()
    ) -> None:
        variables = {**TASK_VARIABLES, **TRANSITION_VARIABLES, **output_variables(declared)}
        self.events = {
            event: [(to, Rule(src, variables, where=f"transitions.{event}[{i}]")) for i, (to, src) in enumerate(rules)]
            for event, rules in events.items()
        }

    def target(
        self, event: str, task: Task, *, landed: bool = False, outputs: Mapping[str, Any] | None = None
    ) -> CanonicalStatus | None:
        data = {**task_data(task), "run.event": event, "run.landed": landed, **(outputs or {})}
        return next((to for to, rule in self.events.get(event, []) if rule(data)), None)


class WhenCondition:
    """A step's `when:` or an edge condition, checked against the task, the run's sections and the
    workflow's required outputs; an optional output is no variable, so a condition cannot read it
    (ADR-0003)."""

    def __init__(
        self, source: str, declared: Collection[str], *, modules: Collection[str] = (), where: str = "when"
    ) -> None:
        self.modules = list(modules)
        self.engine_variables = {**WHEN_VARIABLES, **snapshot_variables(modules)}
        self.variables = {**TASK_VARIABLES, **self.engine_variables, **output_variables(declared)}
        self.rule = Rule(source, self.variables, where=where)

    def __call__(
        self,
        task: Task,
        outputs: Mapping[str, Any],
        *,
        fresh: bool = True,
        run_dir: Path | None = None,
        ws: Workspace | None = None,
    ) -> bool:
        """`outputs` holds the declared outputs produced so far, keyed `a.b` as in the engine. The
        engine's sections are read from the engine's own `when:` context; `task.criteria` and
        `task.dod` are lists here, where a template reads them as rendered text."""
        ctx = _task_context(
            task,
            fresh=fresh,
            outputs=dict(outputs),
            run_dir=run_dir,
            modules=self.modules,
            extra=_lane_context(ws) if ws is not None else None,
        )
        data: dict[str, Any] = {}
        for name, kind in self.engine_variables.items():
            value = _lookup(ctx, name)
            data[name] = "" if value is None and kind == T.STRING else value
        data.update(task_data(task))
        data.update({k: v for k, v in outputs.items() if k not in ENGINE_DEFINED_OUTPUTS})
        return self.rule(data)


# ------------------------------------------------------------------ fixtures


def _task(tid: str, **kw: Any) -> Task:
    return Task(id=tid, title=tid, **kw)


BOARD_STATUSES = {"todo": "To Do", "ready": "Ready", "in_progress": "In Progress", "done": "Done"}


# ------------------------------------------------------------------ typing against the context


def test_task_variables_follow_the_task_model() -> None:
    assert TASK_VARIABLES["task.status"] == T.STRING
    assert TASK_VARIABLES["task.labels"] == T.List(T.STRING)
    assert TASK_VARIABLES["task.parent_id"] == T.DYN
    assert TASK_VARIABLES["task.criteria"] == T.List(T.Map(T.STRING, T.DYN))
    assert set(TASK_VARIABLES) == {f"task.{name}" for name in Task.model_fields}


def test_a_misspelt_name_fails_when_the_rule_is_built_with_line_column_and_caret() -> None:
    with pytest.raises(RuleError) as err:
        Rule('task.statu == "ready"', TASK_VARIABLES, where="intake[0]")
    assert str(err.value).splitlines()[0] == "ERROR: intake[0]:1:5: undeclared reference to 'task.statu' (in container '')"
    assert str(err.value).splitlines()[2].strip() == "| ....^"


def test_a_type_mismatch_fails_when_the_rule_is_built() -> None:
    with pytest.raises(RuleError, match=r"no matching overload for '_>_' applied to '\(list\(string\), int\)'"):
        Rule("task.labels > 3", TASK_VARIABLES, where="intake[0]")
    with pytest.raises(RuleError, match=r"no matching overload for '_==_' applied to '\(string, int\)'"):
        Rule("task.status == 3", TASK_VARIABLES, where="intake[0]")


def test_an_assignment_typo_is_a_syntax_error() -> None:
    with pytest.raises(RuleError, match=r"intake\[0\]:1:13: Syntax error"):
        Rule('task.status = "ready"', TASK_VARIABLES, where="intake[0]")


def test_a_rule_that_gives_no_bool_fails_when_it_is_built() -> None:
    with pytest.raises(RuleError, match=r"gives list<string>, a rule gives bool"):
        Rule("task.labels", TASK_VARIABLES, where="when")


def test_a_rule_has_no_function_with_io() -> None:
    for source in ['open("/etc/passwd") == ""', 'env("HOME") == ""', 'exec("ls")']:
        with pytest.raises(RuleError, match="undeclared reference"):
            Rule(source, TASK_VARIABLES, where="when")


def test_an_evaluation_stops_at_the_iteration_budget() -> None:
    rule = Rule("task.labels.all(a, task.labels.all(b, a != b || a == b))", TASK_VARIABLES, where="when")
    assert rule(task_data(_task("T-1", labels=[str(i) for i in range(50)])))
    with pytest.raises(RuleError, match="Iteration budget exceeded"):
        rule(task_data(_task("T-1", labels=[str(i) for i in range(200)])))


# ------------------------------------------------------------------ use case 1: canonical status


BLOCKED = ("blocked", 'board.mapped == "blocked" || (board.mapped != "done" && "blocked" in board.labels)')


def test_canonical_status_rules_reproduce_the_builtin_blocked_label() -> None:
    cel_rules = CelRules(status=[BLOCKED])
    builtin = BuiltinRules(blocked_label="blocked")
    status_map = {**BOARD_STATUSES, "blocked": "Blocked"}
    for board_status in ["To Do", "Ready", "In Progress", "Done", "Blocked", "Unknown"]:
        for labels in ([], ["blocked"], ["blocked", "x"], ["x"]):
            assert cel_rules.canonical_status(board_status, labels, status_map) == builtin.canonical_status(
                board_status, labels, status_map
            ), (board_status, labels)


def test_canonical_status_rules_express_what_the_status_map_cannot() -> None:
    rules = CelRules(
        status=[
            BLOCKED,
            ("todo", 'board.mapped == "ready" && board.labels.exists(l, l.startsWith("needs-"))'),
        ]
    )
    assert rules.canonical_status("Ready", ["needs-design"], BOARD_STATUSES) == "todo"
    assert rules.canonical_status("Ready", ["design"], BOARD_STATUSES) == "ready"
    assert rules.canonical_status("Done", ["blocked"], BOARD_STATUSES) == "done"


# ------------------------------------------------------------------ use case 2: intake


def test_intake_rules_reproduce_the_builtin_intake_through_select_tasks() -> None:
    tasks = [
        _task("T-1", status="ready", labels=["dopflow"]),
        _task("T-2", status="ready"),
        _task("T-3", status="todo", labels=["dopflow"]),
    ]
    builtin = BuiltinRules(intake=IntakeConfig(status=["ready"], labels=["dopflow"]))
    cel_rules = CelRules(intake=['task.status == "ready"', '"dopflow" in task.labels'])
    cel_admitted, cel_skipped = select_tasks(tasks, cel_rules)
    builtin_admitted, builtin_skipped = select_tasks(tasks, builtin)
    assert [t.id for t in cel_admitted] == [t.id for t in builtin_admitted] == ["T-1"]
    assert [(t.id, reason) for t, reason in cel_skipped] == [
        ("T-2", 'intake rule `"dopflow" in task.labels` does not hold'),
        ("T-3", 'intake rule `task.status == "ready"` does not hold'),
    ]
    assert [t.id for t, _ in builtin_skipped] == ["T-2", "T-3"]


def test_intake_rules_read_criteria_and_meta() -> None:
    rules = CelRules(
        intake=[
            'task.status == "ready" && !("wip" in task.labels)',
            'task.criteria.all(c, c.verifier != "human")',
            '!("milestone" in task.meta) || task.meta.milestone == "m-0"',
        ]
    )
    agent_only = [{"number": 1, "text": "x", "verifier": "agent"}]
    assert rules.intake(_task("T-1", criteria=agent_only, meta={"milestone": "m-0"})) is None
    assert rules.intake(_task("T-2", criteria=agent_only)) is None
    assert rules.intake(_task("T-3", criteria=[{"number": 1, "text": "x", "verifier": "human"}])) is not None
    assert rules.intake(_task("T-4", criteria=agent_only, meta={"milestone": "m-1"})) is not None
    assert rules.intake(_task("T-5", labels=["wip"])) is not None


# ------------------------------------------------------------------ use case 3: transition criteria


def test_transition_criteria_pick_the_first_status_whose_rule_holds() -> None:
    transitions = CelTransitions(
        {
            "success": [
                ("done", "run.landed && task.criteria.all(c, c.checked)"),
                ("in_review", "true"),
            ],
            "failure": [("blocked", '"security" in task.labels')],
        }
    )
    checked = [{"number": 1, "text": "x", "checked": True}]
    open_item = [{"number": 1, "text": "x", "checked": False}]
    assert transitions.target("success", _task("T-1", criteria=checked), landed=True) == "done"
    assert transitions.target("success", _task("T-1", criteria=open_item), landed=True) == "in_review"
    assert transitions.target("success", _task("T-1", criteria=checked), landed=False) == "in_review"
    assert transitions.target("failure", _task("T-1", labels=["security"])) == "blocked"
    assert transitions.target("failure", _task("T-1")) is None


def test_transition_criteria_read_declared_outputs_by_their_schema() -> None:
    transitions = CelTransitions(
        {"success": [("in_review", 'review.criteria.all(c, c.met) && commit.message != ""')]},
        declared=["review.criteria", "commit.message"],
    )
    met = {"review.criteria": [{"kind": "ac", "index": 1, "met": True}], "commit.message": "Add x"}
    assert transitions.target("success", _task("T-1"), outputs=met) == "in_review"
    with pytest.raises(RuleError, match="no matching overload"):
        CelTransitions({"success": [("done", "commit.message == true")]}, declared=["commit.message"])


# ------------------------------------------------------------------ use case 4: step `when:` conditions


def _required_outputs(workflow: WorkflowSpec) -> list[str]:
    """The outputs a `when:` may read: every declared output no module declares optional, each
    `file-tasks` step's `into`, and each pool's `<id>.landed` / `<id>.not_landed`."""
    into = {step.into for steps in workflow.flows.values() for step in steps if step.into}
    pools = {
        f"{step.step_id}.{key}"
        for steps in workflow.flows.values()
        for step in steps
        if step.type == "pool"
        for key in ("landed", "not_landed")
    }
    return sorted(
        {key for mod in workflow.modules.values() for key in mod.outputs if key not in mod.optional_outputs}
        - ENGINE_DEFINED_OUTPUTS
        | into
        | pools
    )


@pytest.mark.parametrize("workflow_file", ["dopflow.yaml", "examples/build.yaml"])
def test_every_condition_of_the_shipped_workflows_checks_unchanged(workflow_file: str) -> None:
    path = ROOT / workflow_file
    workflow = load_workflow(path)
    declared = _required_outputs(workflow)
    conditions = [
        (f"{flow}/{step.step_id}.{what}", expr)
        for flow, steps in workflow.flows.items()
        for step in steps
        for what, expr in [
            ("when", step.when),
            ("on_fail.when", step.on_fail.when if step.on_fail else None),
            ("on_findings.when", step.on_findings.when if step.on_findings else None),
        ]
        if expr
    ]
    assert conditions
    for where, expr in conditions:
        WhenCondition(expr, declared, modules=workflow.modules, where=where)


def test_when_reads_task_run_and_outputs() -> None:
    declared = ["review.findings", "verify.has_new_reds"]
    task = _task("T-1", labels=["security"])
    assert WhenCondition("'security' in task.labels", declared)(task, {})
    assert WhenCondition("run.fresh", declared)(task, {}, fresh=True)
    assert not WhenCondition("run.fresh", declared)(task, {}, fresh=False)
    findings = [{"severity": "high", "title": "x", "body": "y"}]
    has_high = WhenCondition('review.findings.exists(f, f.severity == "high")', declared)
    assert has_high(task, {"review.findings": findings})
    assert not WhenCondition("size(review.findings) > 0", declared)(task, {"review.findings": []})
    assert WhenCondition("failure.error.contains('timeout')", declared)(task, {"failure.error": "a timeout"})


def test_when_on_an_output_no_node_produced_yet_raises_unproduced_output() -> None:
    condition = WhenCondition("verify.has_new_reds", ["verify.has_new_reds"])
    with pytest.raises(UnproducedOutput) as err:
        condition(_task("T-1"), {})
    assert err.value.key == "verify.has_new_reds"


def test_when_cannot_read_an_undeclared_output() -> None:
    with pytest.raises(RuleError, match="undeclared reference to 'implement.summary'"):
        WhenCondition('implement.summary != ""', declared=["review.findings"])


def test_when_cannot_read_an_output_the_workflow_declares_optional() -> None:
    workflow = WorkflowSpec.model_validate(
        {
            "name": "t",
            "modules": {
                "implement": {
                    "type": "agent",
                    "prompt": "implement",
                    "outputs": ["implement.findings", {"name": "implement.summary", "optional": True}],
                },
            },
            "flows": {"build": [{"use": "implement"}]},
        }
    )
    declared = _required_outputs(workflow)
    assert declared == ["implement.findings"]
    WhenCondition("size(implement.findings) > 0", declared, modules=workflow.modules)
    for source in ['implement.summary != ""', 'history.implement.summary.size() > 0']:
        with pytest.raises(RuleError, match="undeclared reference to '(history.)?implement.summary'"):
            WhenCondition(source, declared, modules=workflow.modules)


def _leaf_names(section: Mapping[str, Any], prefix: str = "") -> set[str]:
    """Every dotted name below `section` that holds a value; `task`, its aliases and `snapshots`
    stop one level down, where a value is a task field or a module's list."""
    names: set[str] = set()
    for key, value in section.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and value and prefix.split(".")[0] not in {"task", "unit", "snapshots", *DEPRECATED_CONTEXT_NAMES}:
            names |= _leaf_names(value, f"{name}.")
        elif not (isinstance(value, dict) and not value):
            names.add(name)
    return names


def test_when_variables_cover_every_name_the_engine_context_offers(tmp_path: Path) -> None:
    ws = Workspace(lane="l1", path=tmp_path, branch="dop/l1", base_name="main", base_dir=tmp_path)
    declared = ["review.findings", "review.has_fix_tasks"]
    task = _task("T-1", meta={"milestone": "m-0"}, criteria=["#1 x"])
    outputs = {"review.findings": [], "review.has_fix_tasks": False, "failure.node": "build/x"}
    ctx = _task_context(
        task, fresh=True, outputs=outputs, run_dir=tmp_path / "r1", modules=["implement"], extra=_lane_context(ws)
    )
    offered = _leaf_names(ctx)
    variables = WhenCondition("true", declared, modules=["implement"]).variables
    legacy_unit = {f"unit.{field}" for field in Task.model_fields} - {"unit.id"}
    dropped = {
        n for n in offered if n.split(".")[0] in NOT_RULE_VARIABLES or n in NOT_RULE_VARIABLES or n in legacy_unit
    }
    assert dropped == {f"{old}.{field}" for old in DEPRECATED_CONTEXT_NAMES for field in Task.model_fields} | legacy_unit | {
        "review.has_fix_leaves"
    }
    assert offered - dropped <= set(variables), sorted(offered - dropped - set(variables))
    assert "attempt" not in ctx


def test_when_reads_milestone_lane_base_snapshots_and_criteria_as_a_list(tmp_path: Path) -> None:
    ws = Workspace(lane="l1", path=tmp_path, branch="dop/l1", base_name="main", base_dir=tmp_path)
    task = _task("T-1", meta={"milestone": "m-0"}, criteria=[{"number": 1, "text": "x", "checked": True}])
    source = (
        'milestone == "m-0" && base.ref == "main" && lane.branch.startsWith("dop/")'
        ' && run.dir.endsWith("/r1") && size(snapshots.implement) == 0 && task.criteria.all(c, c.checked)'
    )
    condition = WhenCondition(source, [], modules=["implement"])
    assert condition(task, {}, run_dir=tmp_path / "r1", ws=ws)
    assert not condition(task, {}, run_dir=tmp_path / "r1")


def test_when_findings_are_typed_by_their_schema() -> None:
    with pytest.raises(RuleError, match="gives list"):
        WhenCondition("review.findings", ["review.findings"])
    with pytest.raises(RuleError, match="no matching overload"):
        WhenCondition("review.findings == true", ["review.findings"])


def test_when_reads_an_untyped_output_dynamically_and_fails_on_a_non_bool() -> None:
    condition = WhenCondition("diagnosis.verdict", ["diagnosis.verdict"])
    with pytest.raises(RuleError, match="gave 'escalate', a rule gives bool"):
        condition(_task("T-1"), {"diagnosis.verdict": "escalate"})
    assert WhenCondition("diagnosis.verdict == 'escalate'", ["diagnosis.verdict"])(
        _task("T-1"), {"diagnosis.verdict": "escalate"}
    )
