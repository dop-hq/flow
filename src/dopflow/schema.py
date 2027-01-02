"""Pydantic schemas and static graph validators for workflow.yaml and policy.yaml."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, cast, get_args

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from dopflow.choices import OnBusy, PoolIntake, PoolOrder, Prefer
from dopflow.conditions import ConditionError, parse_condition
from dopflow.outputs import (
    PARK_KEY,
    TASK_DRAFTS,
    has_typed_shape,
    is_findings_key,
    is_verdicts_key,
    output_aliases,
)
from dopflow.protocols import AccessLevel, CanonicalStatus, Severity, TokenUsage
from dopflow.rules import BuiltinRules, ConflictRule, IntakeConfig, UnitConfig
from dopflow.unit_plan import PLAN_KEY
from dopflow.workflow_files import (
    WorkflowDocument,
    WorkflowFileError,
    WorkflowLayer,
    explain,
    read_document,
    stated_in,
)

ModuleType = Literal["exec", "agent"]
SessionMode = Literal["fresh", "resume"]
OnDetached = Literal["run", "skip", "fail"]


def _non_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("description is empty: leave it out, or say what this part of the workflow does")
    return value


DescriptionText = Annotated[str, AfterValidator(_non_blank)]
"""A `description:` of the workflow, a flow, a module or a step: prose for the people who read the
workflow. The engine never renders it and no prompt, command or condition reads it."""


TaskEvent = Literal["start", "success", "landed", "failure", "exhausted", "parked"]
TASK_EVENTS: tuple[str, ...] = get_args(TaskEvent)


class LabelChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    add: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


class TaskTransition(BaseModel):
    """What dopflow writes to the board on one run event: a canonical status, label changes and a
    comment rendered with the prompt context plus `transition.event`, `transition.reason`,
    `transition.kind` (the park's kind, empty for other events), `transition.findings` and the
    task's latest attempt in the run as `attempt.ref`
    (`<run>/<node>#<attempt>`), `attempt.runner` and `attempt.label`."""

    model_config = ConfigDict(extra="forbid")

    to: CanonicalStatus
    labels: LabelChange = Field(default_factory=LabelChange)
    comment: str | None = None


class TaskTransitions(BaseModel):
    """Board writes per run event. `start`: a fresh run the intake admitted, before the first node
    (the lane becomes the owner); `success`: the run ends ok without landing (after checking met
    criteria); `landed`: the run ends ok and its `scheduler.land` flow merged the lane (after checking
    met criteria), and when `landed` is not configured such a run applies `success`; `failure`: the
    run fails and no loop ran out (a failed landing included); `exhausted`: a bounded loop ran out
    and failed the run; `parked`: a node delivered `task.park`, which ends the run without failing
    it (`transition.reason` and `transition.kind` carry the park's). An event set to null, and
    `failure`, `exhausted` and `parked` by default, write nothing."""

    model_config = ConfigDict(extra="forbid")

    start: TaskTransition | None = Field(default_factory=lambda: TaskTransition(to="in_progress"))
    success: TaskTransition | None = Field(default_factory=lambda: TaskTransition(to="in_review"))
    landed: TaskTransition | None = None
    failure: TaskTransition | None = None
    exhausted: TaskTransition | None = None
    parked: TaskTransition | None = None

    @model_validator(mode="before")
    @classmethod
    def _known_events(cls, data: Any) -> Any:
        if isinstance(data, dict):
            unknown = sorted(str(k) for k in data if k not in TASK_EVENTS)
            if unknown:
                raise ValueError(
                    f"unknown transition event {', '.join(unknown)}; valid events: {', '.join(TASK_EVENTS)}"
                )
        return data

    def for_event(self, event: TaskEvent) -> TaskTransition | None:
        return cast(TaskTransition | None, getattr(self, event))

    def ok_event(self, landed: bool) -> TaskEvent:
        """The event an ok run applies: `landed` when the run landed and `landed` is configured
        (an explicit null included), `success` otherwise."""
        return "landed" if landed and "landed" in self.model_fields_set else "success"


class AttemptComment(BaseModel):
    """`tasks.comments` entry: after each attempt of the step `node` (a step id in any flow), the
    engine renders `template` and posts the text as a board comment, headed as a step comment,
    with the run id and attempt. The template sees the prompt context, `attempt.ref`, `attempt.node`,
    `attempt.number`, and the attempt's own declared outputs as `output.<key>` (for example
    `{{output.implement.summary}}`; empty when the attempt left it out), `attempt.result` (a review's
    `findings: 1 high, 2 medium`) and `attempt.audit` (the `dop audit` call for the full output). An empty rendering posts nothing."""

    model_config = ConfigDict(extra="forbid")

    node: str
    template: str


UNCHECKED_PLUGINS = "unchecked_plugins"
"""A validation context key: with it true, a workflow whose task provider, or a policy whose
notifiers or sandbox provider, are not installed here still validates, their options unchecked, so
a reader of workflows and policies needs none of them installed."""


def _plugins_unchecked(info: ValidationInfo) -> bool:
    return bool(isinstance(info.context, dict) and info.context.get(UNCHECKED_PLUGINS))


class TaskConfig(BaseModel):
    """`tasks:` block: what the engine reads of the task board, plus `options`, which belong to the
    provider `provider` names and which it validates with its own model (see `dopflow.plugins`)."""

    model_config = ConfigDict(extra="forbid")

    provider: str = "yaml"
    options: dict[str, Any] = Field(default_factory=dict)
    """The task provider's own options, validated by the provider (`options_model`)."""
    conflict_rule: ConflictRule = "hard-paths"
    """Whether an admitted task waits while its `paths` overlap a running task's (`hard-paths`) or
    not (`none`); a task without paths never waits for paths."""
    blocked_label: str | None = None
    """A task carrying this label reads as `blocked`; writing `blocked` adds it when the provider
    maps no board status to `blocked`."""
    comments: list[AttemptComment] = Field(default_factory=list)
    """Board comments per node attempt, posted only through a provider that declares `can_comment`.
    With at least one entry, the end of a run also posts one note summarizing the run."""
    transitions: TaskTransitions = Field(default_factory=TaskTransitions)

    @model_validator(mode="before")
    @classmethod
    def _provider_options_under_options(cls, data: Any) -> Any:
        """A key the provider's options model knows, written directly under `tasks`, fails naming
        `tasks.options.<key>`; any other unknown key fails as an extra input."""
        if not isinstance(data, dict):
            return data
        unknown = [str(k) for k in data if k not in cls.model_fields]
        if not unknown:
            return data
        from dopflow.plugins import task_provider_options_model

        provider = str(data.get("provider", cls.model_fields["provider"].default))
        try:
            model = task_provider_options_model(provider)
        except KeyError:
            return data
        moved = sorted(k for k in unknown if model is not None and k in model.model_fields)
        if moved:
            raise ValueError(
                f"{', '.join(f'tasks.{k}' for k in moved)}: an option of task provider '{provider}', "
                f"set it as {', '.join(f'tasks.options.{k}' for k in moved)}"
            )
        return data

    @field_validator("provider")
    @classmethod
    def _known_provider(cls, value: str, info: ValidationInfo) -> str:
        from dopflow.plugins import available_task_providers, missing_provider_message

        installed = available_task_providers()
        if value not in installed and not _plugins_unchecked(info):
            raise ValueError(missing_provider_message("task provider", value, installed))
        return value

    @model_validator(mode="after")
    def _provider_validates_options(self, info: ValidationInfo) -> TaskConfig:

        from dopflow.plugins import available_task_providers, task_provider_options_model

        if _plugins_unchecked(info) and self.provider not in available_task_providers():
            return self
        model = task_provider_options_model(self.provider)
        if model is None:
            if self.options:
                paths = ", ".join(f"tasks.options.{k}" for k in self.options)
                raise ValueError(f"{paths}: task provider '{self.provider}' takes no options")
            return self
        try:
            model.model_validate(self.options)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(['tasks.options', *(str(part) for part in err['loc'])])}: {err['msg']}"
                for err in exc.errors()
            )
            raise ValueError(f"invalid {self.provider} option: {problems}") from None
        return self


EXPERIMENT_PREFIX = "experiment."
"""A declared output named `experiment.<name>` is the task's arm in experiment `<name>`."""


class OutputDecl(BaseModel):
    """One `outputs:` entry written as a mapping: `{name: implement.summary, optional: true}`.

    `enum` is the closed set of strings the output takes, such as `[fix, escalate, abort]`.
    `record: true` marks the output as a measurement: `dop report --json` lists the task's latest
    value of it under `records`; the engine gives it no other meaning."""

    model_config = ConfigDict(extra="forbid")

    name: str
    optional: bool = False
    enum: list[str] | None = Field(default=None, min_length=1)
    record: bool = False

    @model_validator(mode="after")
    def _check_enum(self) -> OutputDecl:
        if self.enum is not None and has_typed_shape(self.name):
            raise ValueError(f"output '{self.name}' has a shape of its own and takes no enum")
        return self


class RetryOnExit(BaseModel):
    """`retry_on_exit` of an exec module: the exit codes that run the command again."""

    model_config = ConfigDict(extra="forbid")

    codes: list[int] = Field(min_length=1)
    """Exit codes (1..255) that retry the command."""
    max: int = Field(default=3, ge=1, le=20)
    """How many times the command runs again before the node parks the run."""
    wait_seconds: float = Field(default=60, ge=0)
    """The pause before each rerun."""

    @field_validator("codes")
    @classmethod
    def _codes_in_range(cls, codes: list[int]) -> list[int]:
        if any(not 1 <= c <= 255 for c in codes):
            raise ValueError("retry_on_exit codes are exit codes between 1 and 255")
        return codes


class ModuleSpec(BaseModel):
    """Reusable node definition referenced by flow steps.

    `outputs` lists the declared output names. An entry is a name (a required output) or a mapping
    `{name: <key>, optional: true, enum: [...], record: true}`; the names of optional outputs also
    land in `optional_outputs`, each declared enum in `output_enums`, and the names of recorded
    outputs in `recorded_outputs`.
    A missing optional output does not fail the node, and no `when:`, edge condition or findings loop
    may read one (ADR-0003). `task.park` is always optional: a session that delivers it parks the
    task and ends the run with the task event `parked`."""

    model_config = ConfigDict(extra="forbid")

    type: ModuleType
    description: DescriptionText | None = None
    """What the module does, for the people who read the workflow; no prompt or command reads it."""
    access: AccessLevel = "worktree-write"
    requires: str | None = None
    cmd: str | None = None
    prompt: str | None = None
    resume_prompt: str | None = None
    """An agent module only: a second prompt, a file name or inline text like `prompt`, sent in its
    place when the node runs again and continues its session (`session: resume`; the full `prompt`
    goes to every other start)."""
    # Where the prompt file is read from. "workflow" (default): the workflow directory only, which
    # no node's agents write. "lane": the lane worktree first, so a task may change the prompts it
    # is run with; the agent that edits the file then also writes its own later instructions.
    prompt_source: Literal["workflow", "lane"] = "workflow"
    session: SessionMode = "fresh"
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    optional_outputs: list[str] = Field(default_factory=list)
    output_enums: dict[str, list[str]] = Field(default_factory=dict)
    """The closed set of strings an output takes, by key: a delivered value outside it fails the node."""
    recorded_outputs: list[str] = Field(default_factory=list)
    """Outputs declared with `record: true`: measurements `dop report --json` lists per task."""
    lock: str | None = None
    """Name of a lock the node holds while it runs: nodes holding the same lock run at most as many
    at once as `policy.yaml` `locks:` counts for it, across every run on the machine; a lock it does
    not list counts 1 across the lanes of one `dop` process."""
    interactive: bool = False
    """An exec module only: when `dop run` is attached to a terminal, the command gets its stdin,
    stdout and stderr, one interactive node at a time; without a terminal it runs with stdin closed
    and decides its default itself. Its streams then reach no log, so it declares no outputs."""
    on_detached: OnDetached = "run"
    """An interactive exec module only: what happens when `dop run` has no attached terminal (such
    as `--detach` or a pipe). `run` (default) runs the command with stdin closed; `skip` skips the
    node and journals a warning; `fail` refuses `dop run --detach` before starting and fails the
    node when reached without a terminal."""
    park_on_exit: int | None = Field(default=None, ge=1, le=255)
    """An exec module only: when the command exits with this code (1..255), the node parks the run
    interrupted (freeing its scheduler slot so `dop resume` continues it) with the command's stderr
    or stdout as the reason, instead of failing the run."""
    retry_on_exit: RetryOnExit | None = None
    """An exec module only: when the command exits with one of `codes`, it runs again after
    `wait_seconds`, in the same attempt, at most `max` times. Past that the node parks the run like
    `park_on_exit`, so a code that says the machine and not the work was at fault never reaches an
    `on_fail` edge. A code listed here is not also a `park_on_exit` code."""
    on_blocked: Literal["wait", "fail"] = "wait"
    """An agent module only: what happens when no account of its route is free of a quota block, or
    its session ends on the account limit. `wait` (default) waits for the reset and parks the run
    beyond `policy.wait_for_reset_up_to_min`; `fail` fails the node at once, so that the step's
    `on_fail` edge decides. An account at `max_concurrent` is waited for either way."""
    _output_shapes: dict[str, str] = PrivateAttr(default_factory=dict)
    residual_findings: Literal["note", "ignore"] = "note"
    """What happens to the findings an `on_findings` loop of this review leaves open (below
    `min_severity`, with `actionable: false`, or still open when it ends with `exhausted: pass`):
    `note` posts them as one board note at the end of the run, `ignore` leaves them in the journal only."""

    @field_validator("type", mode="before")
    @classmethod
    def _reject_controller(cls, value: object) -> object:
        if value == "controller":
            raise ValueError(
                "dopflow has no module type 'controller' (ADR-0001 P1: a session is opaque, "
                "so internal orchestration is invisible to dopflow); use type: agent"
            )
        if value == "review":
            raise ValueError(
                "dopflow has no module type 'review' (a review is a role: an agent or exec module "
                "whose outputs declare review.findings); use type: agent or type: exec"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def _split_optional_outputs(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("outputs"), list):
            return data
        names: list[Any] = []
        optional: list[str] = list(data.get("optional_outputs") or [])
        enums: dict[str, Any] = dict(data.get("output_enums") or {})
        recorded: list[str] = list(data.get("recorded_outputs") or [])
        for entry in data["outputs"]:
            if isinstance(entry, dict):
                decl = OutputDecl.model_validate(entry)
                names.append(decl.name)
                if decl.optional and decl.name not in optional:
                    optional.append(decl.name)
                if decl.enum is not None:
                    enums[decl.name] = decl.enum
                if decl.record and decl.name not in recorded:
                    recorded.append(decl.name)
            else:
                names.append(entry)
        if PARK_KEY in names and PARK_KEY not in optional:
            optional.append(PARK_KEY)
        optional += [k for k in names if isinstance(k, str) and is_verdicts_key(k) and k not in optional]
        return {
            **data,
            "outputs": names,
            "optional_outputs": optional,
            "output_enums": enums,
            "recorded_outputs": recorded,
        }

    @model_validator(mode="after")
    def _check_optional_outputs(self) -> ModuleSpec:
        undeclared = [k for k in self.optional_outputs if k not in self.outputs]
        if undeclared:
            raise ValueError(f"optional_outputs {', '.join(undeclared)} not among the module's outputs")
        undeclared = [k for k in self.output_enums if k not in self.outputs]
        if undeclared:
            raise ValueError(f"output_enums {', '.join(undeclared)} not among the module's outputs")
        undeclared = [k for k in self.recorded_outputs if k not in self.outputs]
        if undeclared:
            raise ValueError(f"recorded_outputs {', '.join(undeclared)} not among the module's outputs")
        for key, enum in self.output_enums.items():
            if not enum:
                raise ValueError(f"output '{key}': an enum lists at least one value")
            if has_typed_shape(key):
                raise ValueError(f"output '{key}' has a shape of its own and takes no enum")
        return self

    @property
    def output_shapes(self) -> dict[str, str]:
        """The shape the workflow gives an output, by key: `task-drafts` (`TASK_DRAFTS`) for an output
        a `file-tasks` step reads. `WorkflowSpec` sets it; a delivered value of another shape fails
        the node."""
        return self._output_shapes

    def output_labels(self) -> list[str]:
        """The declared outputs as `dop plan` shows them: `<key>`, or `<key> (optional)`."""
        return [f"{k} (optional)" if k in self.optional_outputs else k for k in self.outputs]

    @model_validator(mode="after")
    def _check_required_fields(self) -> ModuleSpec:
        if self.type == "exec" and not self.cmd:
            raise ValueError("exec module requires 'cmd'")
        if self.type == "agent" and not self.prompt:
            raise ValueError(f"{self.type} module requires 'prompt'")
        if self.resume_prompt and self.type != "agent":
            raise ValueError("only an agent module may set resume_prompt")
        if self.interactive and self.type != "exec":
            raise ValueError("only an exec module may be interactive")
        if self.interactive and self.outputs:
            raise ValueError("an interactive module declares no outputs: its stdout may go to the terminal")
        if self.on_detached != "run" and not self.interactive:
            raise ValueError("on_detached requires interactive: true")
        if self.park_on_exit is not None and self.type != "exec":
            raise ValueError("only an exec module may set park_on_exit")
        if self.on_blocked != "wait" and self.type != "agent":
            raise ValueError("only an agent module may set on_blocked")
        if self.retry_on_exit is not None and self.type != "exec":
            raise ValueError("only an exec module may set retry_on_exit")
        if self.retry_on_exit is not None and self.park_on_exit in self.retry_on_exit.codes:
            raise ValueError(f"exit code {self.park_on_exit} is both a park_on_exit and a retry_on_exit code")
        return self


class EdgeSpec(BaseModel):
    """Bounded edge triggered by failure or review findings.

    `min_severity`, `stop_on_stagnation`, `exhausted` and `fail_severity` shape an `on_findings`
    loop: only actionable findings at or above `min_severity` block; with `stop_on_stagnation` the
    loop ends once the edge was taken on an attempt and the next one has at least as many blocking
    findings; a loop that ends (stagnation or `max`) fails the flow (`exhausted: fail`) or lets it go on
    (`exhausted: pass`), except that with `fail_severity` an actionable finding at or above
    `fail_severity` still fails the flow as exhausted.

    `park` shapes an `on_fail` edge with `call`: when the call fails, or the edge was taken `max`
    times, the run parks on the failing step instead of failing, and a resume runs that step again.
    """

    model_config = ConfigDict(extra="forbid")

    goto: str | None = None
    call: str | None = None
    then: str | None = None
    session: SessionMode | None = None
    when: str | None = None
    max: int = Field(ge=1)
    min_severity: Severity = "low"
    stop_on_stagnation: bool = False
    exhausted: Literal["fail", "pass"] = "fail"
    fail_severity: Severity | None = None
    park: bool = False

    @model_validator(mode="after")
    def _check_target(self) -> EdgeSpec:
        if bool(self.goto) == bool(self.call):
            raise ValueError("edge must set exactly one of 'goto' or 'call'")
        if self.park and not self.call:
            raise ValueError("park needs 'call': the run parks when the called module or flow fails")
        return self


_FINDINGS_ONLY = {"min_severity", "stop_on_stagnation", "exhausted", "fail_severity"}

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


RESERVED_PREFIXES = frozenset(
    {
        "task", "unit", "leaf", "run", "runs", "base", "lane", "attempt", "diff", "failure",
        "history", "snapshots", "milestone", "output", "outputs", "transition", "wave", "package",
    }
)
"""Top-level names of the engine's own template context; a declared output under one would shadow
or be shadowed by it."""

TASK_CONTEXT_NAMES = frozenset({"task", "unit", "leaf", "package"})
"""The context names of a run's task: `task` and its deprecated names, and `package`, which a wave
step lacks."""

_TEMPLATE_NAME = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")

ENGINE_DEFINED_OUTPUTS = frozenset({PARK_KEY, PLAN_KEY, "diff.files", "diff.lines", "diff.touches_tests"})
"""Declared outputs under a reserved name that the engine defines: `task.park`, `unit.packages` (the
split of a unit into packages), and the `diff` figures a node delivers for a workspace provider
without `diff_stats`."""

_OUTPUT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*")


def expression_names(expr: str | None) -> set[str]:
    """The dotted names a `when:`, `items:` or edge condition looks up; quoted literals are values."""
    if not expr:
        return set()
    return set(_NAME.findall(_QUOTED.sub(" ", expr)))


def enum_outputs(modules: Mapping[str, ModuleSpec]) -> dict[str, list[str]]:
    """Every output the modules declare with an enum, with its values in declared order; an output
    some module declares without an enum is left out, since it can hold any value."""
    enums: dict[str, dict[str, None]] = {}
    free: set[str] = set()
    for mod in modules.values():
        for key in mod.outputs:
            if key in mod.output_enums:
                enums.setdefault(key, {}).update(dict.fromkeys(mod.output_enums[key]))
            else:
                free.add(key)
    return {key: list(values) for key, values in enums.items() if key not in free}


def reads_output(names: set[str], key: str) -> bool:
    """Whether any of `names` may read output `key`: as `<key>` or `history.<key>`, or below either."""
    refs = (key, f"history.{key}")
    return any(n == ref or n.startswith(ref + ".") for n in names for ref in refs)


class ReadIssue(NamedTuple):
    """A read a wave or a parallel step cannot satisfy: its message, and the flow with the step or module that reads."""

    message: str
    flow: str
    step: str | None = None
    module: str | None = None


StepType = Literal["pool", "subflow", "file-tasks", "switch", "parallel"]
LandPer = Literal["unit", "task"]


def _owner(name: str) -> str:
    """`module '<name>'`, or a `step '<id>'` label as it stands."""
    return name if name.startswith("step '") else f"module '{name}'"


class StepSpec(BaseModel):
    """One node inside a named flow.

    A `file-tasks` step creates a board task per task draft of the output `from:` names, through the
    task provider, and delivers the created task IDs, in draft order, as the output `into:` names;
    `labels:` are templates rendered and added to every created task.

    A `parallel` step runs its `modules`, read-only agent modules, at the same time and delivers the
    members that failed as the output `into:` names (ADR-0013)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str | None = None
    use: str | None = None
    type: StepType | None = None
    description: DescriptionText | None = None
    """What the step does in its flow, for the people who read the workflow; no prompt or command reads it."""
    from_: str | None = Field(default=None, alias="from")
    into: str | None = None
    labels: list[str] | None = None
    when: str | None = None
    concurrency: int | None = Field(default=None, ge=1)
    items: str | None = None
    run: str | None = None
    by: str | None = None
    """A `switch` step's enum output whose value selects the case flow."""
    cases: dict[str, str] | None = None
    """A `switch` step's mapping of enum output values to flow names."""
    default: str | None = None
    """A `switch` step's fallback flow for any enum value not named in `cases`."""
    modules: list[str] | None = None
    """A `parallel` step's members: the read-only agent modules it runs at the same time."""
    min: int | None = Field(default=None, ge=0)
    """How many members of a `parallel` step must deliver for the step to pass (default 1)."""
    land_per: LandPer | None = None
    """A pool's landing of a unit of several tasks: `unit` (the default) lands the unit once after
    its last task, `task` lands after each task's pass."""
    split: str | None = None
    """A pool's unit plan: the module whose declared output `unit.packages` splits the tasks of a
    unit into packages before the unit run's first pass. Without it every task is a package."""
    order: PoolOrder | None = None
    """A pool's start order: `critical-path` (the default) starts the unit heading the longest
    dependency chain first, `board` starts units in board order."""
    intake: PoolIntake | None = None
    """Whether a pool over `wave.units` runs the units it started with (`fixed`, the default) or also
    takes in what the intake admits while it runs (`live`)."""
    lock: str | None = None
    """Lock this step's node holds while it runs, over the module's `lock`."""
    on_fail: EdgeSpec | None = None
    on_findings: EdgeSpec | None = None

    @property
    def step_id(self) -> str:
        return self.id or self.use or self.run or "step"

    @property
    def min_delivered(self) -> int:
        """How many members of a `parallel` step must deliver: its `min`, else 1."""
        return 1 if self.min is None else self.min

    def step_nodes(self) -> dict[str, str]:
        """The modules the step runs as nodes, by the step part of their node id: the members of a
        `parallel` step under their module name, else its `use` under the step id."""
        if self.type == "parallel":
            return {name: name for name in self.modules or []}
        return {self.step_id: self.use} if self.use else {}

    def switch_flows(self) -> list[str]:
        """The flows a `switch` step can run, in case order then `default`, each once."""
        if self.type != "switch":
            return []
        targets = list((self.cases or {}).values())
        if self.default:
            targets.append(self.default)
        return list(dict.fromkeys(targets))

    @model_validator(mode="before")
    @classmethod
    def _no_step_conflict_rule(cls, data: Any) -> Any:
        if isinstance(data, dict) and "conflict_rule" in data:
            raise ValueError("conflict_rule is a task setting: set tasks.conflict_rule, not a step's")
        return data

    @model_validator(mode="after")
    def _check_shape(self) -> StepSpec:
        given = {name for name in type(self).model_fields if getattr(self, name) is not None}
        if self.type == "parallel":
            if not self.id or not self.modules or not self.into:
                raise ValueError("parallel step requires 'id', 'modules', and 'into'")
            other = sorted(given - {"id", "type", "modules", "into", "min", "when", "description"})
            if other:
                raise ValueError(
                    f"parallel step '{self.id}' takes no {', '.join(k.rstrip('_') for k in other)}"
                )
            twice = next((name for name in self.modules if self.modules.count(name) > 1), None)
            if twice is not None:
                raise ValueError(f"parallel step '{self.id}' lists module '{twice}' twice")
            if self.min_delivered > len(self.modules):
                raise ValueError(
                    f"parallel step '{self.id}': min {self.min_delivered} is more than its "
                    f"{len(self.modules)} modules"
                )
            return self
        if parallel_keys := {"modules", "min"} & given:
            raise ValueError(f"{', '.join(sorted(parallel_keys))}: only a parallel step takes these")
        file_tasks_keys = {"from_", "into", "labels"} & given
        switch_keys = {"by", "cases", "default"} & given
        if self.type == "file-tasks":
            if not self.id or not self.from_ or not self.into:
                raise ValueError("file-tasks step requires 'id', 'from', and 'into'")
            other = sorted(
                given - {"id", "type", "from_", "into", "labels", "when", "description"}
            )
            if other:
                raise ValueError(f"file-tasks step '{self.id}' takes no {', '.join(other)}")
            return self
        if file_tasks_keys:
            shown = ", ".join(sorted(k.rstrip("_") for k in file_tasks_keys))
            raise ValueError(f"{shown}: only a file-tasks step takes these")
        if self.type == "switch":
            if not self.id or not self.by or not self.cases:
                raise ValueError("switch step requires 'id', 'by', and 'cases'")
            other = sorted(given - {"id", "type", "by", "cases", "default", "when", "description"})
            if other:
                raise ValueError(f"switch step '{self.id}' takes no {', '.join(other)}")
            return self
        if switch_keys:
            shown = ", ".join(sorted(switch_keys))
            raise ValueError(f"{shown}: only a switch step takes these")
        if self.land_per is not None and self.type != "pool":
            raise ValueError("land_per: only a pool step takes it")
        if self.split is not None and self.type != "pool":
            raise ValueError("split: only a pool step takes it")
        if self.order is not None and self.type != "pool":
            raise ValueError("order: only a pool step takes it")
        if self.intake is not None and self.type != "pool":
            raise ValueError("intake: only a pool step takes it")
        if self.intake == "live" and (self.items or "").strip() != "wave.units":
            raise ValueError("intake: live needs items: wave.units; a pool over an output runs the tasks it lists")
        if self.type in {"pool", "subflow"} and (edges := sorted({"on_fail", "on_findings"} & given)):
            raise ValueError(
                f"{self.type} step '{self.step_id}' takes no {', '.join(edges)}: "
                f"set it on a step of the flow it runs"
            )
        if self.type == "pool":
            if not self.id or not self.run or not self.items:
                raise ValueError("pool step requires 'id', 'items', and 'run'")
        elif self.type == "subflow":
            if not self.run:
                raise ValueError("subflow step requires 'run'")
        elif not self.use:
            raise ValueError("step must specify 'use' (a module name) or type 'pool'/'subflow'/'file-tasks'/'switch'/'parallel'")
        return self


class StepOrder:
    """Which modules may have run, and delivered their outputs, before a step of a flow."""

    def __init__(self, wf: WorkflowSpec) -> None:
        self.wf = wf
        self._expanded: dict[str, set[str]] = {}
        self.before = self._flow_entries()

    def _callee(self, target: str | None) -> tuple[str | None, str | None]:
        """`(module, flow)` an edge's `call` runs: a module of that name first, as the engine does."""
        if target is None:
            return None, None
        if target in self.wf.modules:
            return target, None
        return None, target if target in self.wf.flows else None

    def flow_modules(self, flow: str) -> set[str]:
        """Every module a run of `flow` may run, through its steps, edges and nested flows."""
        if flow not in self._expanded:
            self._expanded[flow] = set()
            mods: set[str] = set()
            for step in self.wf.flows.get(flow, []):
                mods |= self.step_modules(step)
            self._expanded[flow] = mods
        return self._expanded[flow]

    def step_modules(self, step: StepSpec, *, edges: bool = True) -> set[str]:
        mods: set[str] = set()
        mods.update(step.step_nodes().values())
        if step.run:
            mods |= self.flow_modules(step.run)
        for target in step.switch_flows():
            mods |= self.flow_modules(target)
        for edge in (step.on_fail, step.on_findings) if edges else ():
            if edge is not None:
                mod, flow = self._callee(edge.call)
                mods |= {mod} if mod else set()
                mods |= self.flow_modules(flow) if flow else set()
        return mods

    def in_flow(self, flow: str, index: int) -> set[str]:
        """Modules of `flow` that may run before its step `index`: the steps before it, and every step
        up to an edge that loops back to it or before it."""
        steps = self.wf.flows[flow]
        ids = {s.step_id: i for i, s in enumerate(steps)}
        last = index - 1
        for j in range(index, len(steps)):
            for edge in (steps[j].on_fail, steps[j].on_findings):
                if edge is not None and edge.goto in ids and ids[edge.goto] <= index:
                    last = max(last, j)
        mods: set[str] = set()
        for step in steps[: last + 1]:
            mods |= self.step_modules(step)
        return mods

    def _flow_entries(self) -> dict[str, set[str] | None]:
        """Per flow, the modules that may have run before it starts; None for a flow nothing runs."""
        wf = self.wf
        before: dict[str, set[str] | None] = {name: None for name in wf.flows}
        if wf.entry in before:
            before[wf.entry] = set()
        land = wf.scheduler.land
        if land in before and land != wf.entry:
            before[land] = self.flow_modules(wf.entry) if wf.entry in wf.flows else set()
        changed = True
        while changed:
            changed = False
            for flow, steps in wf.flows.items():
                start = before[flow]
                if start is None:
                    continue
                for i, step in enumerate(steps):
                    prior = start | self.in_flow(flow, i)
                    callees = [(step.run, prior)] if step.run else []
                    callees.extend((target, prior) for target in step.switch_flows())
                    for edge in (step.on_fail, step.on_findings):
                        _, called = self._callee(edge.call if edge is not None else None)
                        if called:
                            callees.append((called, prior | self.step_modules(step, edges=False)))
                    for callee, seen in callees:
                        current = before.get(callee)
                        if callee in before and (current is None or not seen <= current):
                            before[callee] = (current or set()) | seen
                            changed = True
        return before


class SchedulerConfig(BaseModel):
    """`land` names the flow that lands a lane on its base: after the entry flow ends ok, the engine
    runs it in the same run, journal and lane, for `dop run --only` and the scheduler alike. Without
    it nothing lands; landing changes the user's checkout and is therefore opt-in (ADR-0001 P4).

    `land_branch` names an integration branch for the land flow (static or templated, such as
    `wave/{{wave.id}}`): the engine acquires a worktree of that branch under the workspace
    provider and points `base.ref` and `base.dir` at it for landing, so the base checkout is never
    touched. Requires `land`.

    `release_landed` (default true) gives a landed lane back through the workspace provider after
    its run: the lanes are dopflow's own, under `.dopflow/` (ADR-0001 P4); false keeps them.

    `concurrency` is how many units `dop run` without `--only` runs at once in scheduler mode; the
    accounts' combined `max_concurrent` caps it. A wave workflow takes none: each pool step's
    `concurrency` counts its unit runs."""

    model_config = ConfigDict(extra="forbid")

    land: str | None = None
    land_branch: str | None = None
    release_landed: bool = Field(default=True, strict=True)
    concurrency: int | None = Field(default=None, ge=1)

    @field_validator("land_branch")
    @classmethod
    def _non_blank_land_branch(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("scheduler.land_branch must not be blank")
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def _land_branch_needs_land(self) -> SchedulerConfig:
        if self.land_branch is not None and self.land is None:
            raise ValueError("scheduler.land_branch requires scheduler.land")
        return self

    @model_validator(mode="before")
    @classmethod
    def _no_merge(cls, data: Any) -> Any:
        if isinstance(data, dict) and "merge" in data:
            raise ValueError(
                "scheduler.merge does not exist; name a land flow with scheduler.land "
                "(a flow whose only step merges, e.g. `git -C {{base.dir}} merge --ff-only {{lane.branch}}`, "
                "does what merge: ff-only did)"
            )
        return data


DEFAULT_TEST_PATHS = [
    "test/**",
    "tests/**",
    "**/test/**",
    "**/tests/**",
    "**/test_*",
    "**/*_test.*",
    "**/*.test.*",
    "**/*.spec.*",
]


class DiffConfig(BaseModel):
    """`diff:` block: how the engine reads the lane's change against its base."""

    model_config = ConfigDict(extra="forbid")

    test_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_PATHS))
    """Glob patterns (`*` within a directory, `**` across directories, matched against the path from
    the repository root) of the paths that count as tests for `diff.touches_tests`."""


class JournalConfig(BaseModel):
    """`journal:` block: what the run journals beyond the run itself."""

    model_config = ConfigDict(extra="forbid")

    actor: bool = False
    """Whether the events of an operator action (start, resume, close, accepting resume changes)
    carry `actor`, the `user.name` and `user.email` of git config in the repo the run works on.
    Off by default."""


ResumeOnChange = Literal["warn", "stop"]


class ResumeConfig(BaseModel):
    """`resume:` block: how a resumed run reacts when its configuration items differ from the
    interrupted run's."""

    model_config = ConfigDict(extra="forbid")

    on_change: ResumeOnChange = "warn"
    """`warn` (default) journals the changes, shows them in the resume plan and goes on; `stop`
    ends the resume before its first node, naming each change and the command that accepts them."""


RoundsAcrossRuns = Literal["keep", "reset"]


class RoundsConfig(BaseModel):
    """`rounds:` block: whether edge round counts carry across runs of the same task."""

    model_config = ConfigDict(extra="forbid")

    across_runs: RoundsAcrossRuns = "keep"
    """`keep` (default) starts each edge's round count at the count the task's latest earlier run
    reached, so `max` holds across runs; `reset` starts every new run at 0."""


class WorkflowSpec(BaseModel):
    """Root schema of workflow.yaml."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    name: str
    description: DescriptionText | None = None
    """What the workflow does, for the people who read it; no prompt or command reads it."""
    entry: str = "build"
    tasks: TaskConfig = Field(default_factory=TaskConfig)
    intake: IntakeConfig = Field(default_factory=IntakeConfig)
    units: UnitConfig = Field(default_factory=UnitConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    diff: DiffConfig = Field(default_factory=DiffConfig)
    journal: JournalConfig = Field(default_factory=JournalConfig)
    resume: ResumeConfig = Field(default_factory=ResumeConfig)
    rounds: RoundsConfig = Field(default_factory=RoundsConfig)
    modules: dict[str, ModuleSpec]
    flows: dict[str, list[StepSpec]]
    flow_descriptions: dict[str, DescriptionText] = Field(default_factory=dict)
    """The `description:` of each flow written as a mapping (`flows.<name>: {description, steps}`), by flow."""
    # the text a run journals for this spec; None for a spec built in code
    _source: bytes | None = PrivateAttr(default=None)
    # the files this spec extends, nearest first, and every file it was merged from with its keys
    _extends: tuple[Path, ...] = PrivateAttr(default=())
    _layers: tuple[WorkflowLayer, ...] = PrivateAttr(default=())

    @property
    def source(self) -> bytes | None:
        """The workflow text a run journals: the file as read, or, with `extends` or an expanded
        variable, the merged and expanded workflow; None for a spec built in code."""
        return self._source

    @property
    def extends_files(self) -> tuple[Path, ...]:
        """The base files the workflow extends, nearest first."""
        return self._extends

    def prompt_dirs(self, workflow_dir: Path) -> tuple[Path, ...]:
        """The directories a relative prompt path is looked up in, in order: `workflow_dir`, that
        of the file being run, then those of its bases."""
        return tuple(dict.fromkeys((workflow_dir, *(base.parent for base in self._extends))))

    def name_files(self, loc: Sequence[str], message: str) -> str:
        """`message` about the key at `loc` with the files that state it, for a workflow with
        `extends`; else `message` alone."""
        return message + stated_in(self._layers, loc, message) if self._layers else message

    @model_validator(mode="before")
    @classmethod
    def _flow_mappings(cls, data: Any) -> Any:
        """A flow is a list of steps, or a mapping `{description, steps}` that describes it: the
        mapping's steps become the flow and its description lands in `flow_descriptions`."""
        if not isinstance(data, dict):
            return data
        flows = data.get("flows")
        if not isinstance(flows, dict):
            return data
        steps: dict[Any, Any] = {}
        described: dict[Any, Any] = dict(data.get("flow_descriptions") or {})  # a spec dumped and read again
        for name, value in flows.items():
            if not isinstance(value, dict):
                steps[name] = value
                continue
            extra = sorted(str(key) for key in value if key not in {"description", "steps"})
            if extra:
                raise ValueError(
                    f"flow '{name}': a flow written as a mapping takes description and steps, not {', '.join(extra)}"
                )
            if "steps" not in value:
                raise ValueError(f"flow '{name}': a flow written as a mapping lists its steps under steps")
            steps[name] = value["steps"]
            if value.get("description") is not None:
                described[name] = value["description"]
        return {**data, "flows": steps, "flow_descriptions": described}

    def reached_flows(self) -> list[str]:
        """The flows a run reaches, in the order it reaches them: the entry flow, the flows its pool,
        subflow and `call` steps run, each where it is first reached, then the land flow with its own."""
        order = self._flows_from(self.entry, into_pools=True)
        if self.scheduler.land is not None:
            order += [f for f in self._flows_from(self.scheduler.land, into_pools=True) if f not in order]
        return order

    def flows_of(self, start: str) -> list[str]:
        """The flows a run of flow `start` walks, `start` first; none when there is no such flow."""
        return self._flows_from(start, into_pools=True)

    def flow_order(self) -> list[str]:
        """Every flow: those a run reaches in `reached_flows` order, then those it never reaches (a
        flow only an experiment arm's `flow:` runs, or none), in workflow order."""
        order = self.reached_flows()
        return order + [f for f in self.flows if f not in order]

    def interactive_steps(self) -> list[tuple[str, str, OnDetached]]:
        """Every reachable step whose module is `interactive: true`, as `(node_id, module, on_detached)`."""
        found: list[tuple[str, str, OnDetached]] = []
        for flow_name in self.reached_flows():
            for step in self.flows.get(flow_name, ()):
                if step.use is None:
                    continue
                mod = self.modules.get(step.use)
                if mod is not None and mod.interactive:
                    found.append((f"{flow_name}/{step.step_id}", step.use, mod.on_detached))
        return found

    @property
    def recorded_outputs(self) -> list[str]:
        """The outputs any module declares with `record: true`, in module order, each once."""
        return list(dict.fromkeys(k for mod in self.modules.values() for k in mod.recorded_outputs))

    @property
    def experiment_outputs(self) -> list[str]:
        """The experiments the workflow picks the arm of itself: `<name>` of each declared output
        `experiment.<name>`, each once."""
        return list(
            dict.fromkeys(
                k.removeprefix(EXPERIMENT_PREFIX)
                for mod in self.modules.values()
                for k in mod.outputs
                if k.startswith(EXPERIMENT_PREFIX) and len(k) > len(EXPERIMENT_PREFIX)
            )
        )

    def lane_count(self) -> tuple[int, str]:
        """Units `dop run` runs at once in scheduler mode before the accounts' cap, and where that
        number comes from: `scheduler.concurrency`, else 1."""
        if self.scheduler.concurrency is not None:
            return self.scheduler.concurrency, "scheduler.concurrency"
        return 1, "default, no scheduler.concurrency"

    def _flows_from(self, start: str, *, into_pools: bool) -> list[str]:
        """The flows a run of `start` walks: `start`, the flows its subflow steps and `call` edges
        run, and with `into_pools` the flows of its pool steps; each once, in walk order."""
        seen: list[str] = []

        def walk(flow: str) -> None:
            if flow in seen or flow not in self.flows:
                return
            seen.append(flow)
            for step in self.flows[flow]:
                if step.run and (step.type == "subflow" or (step.type == "pool" and into_pools)):
                    walk(step.run)
                for target in step.switch_flows():
                    walk(target)
                for edge in (step.on_fail, step.on_findings):
                    if edge is not None and edge.call in self.flows:
                        walk(edge.call)

        walk(start)
        return seen

    def wave_pools(self) -> list[tuple[str, StepSpec]]:
        """The pool steps a run of the entry flow reaches, each with its flow, in walk order. A
        workflow with one is a wave workflow (ADR-0005): `dop run` runs it as one wave run."""
        return [
            (flow, step)
            for flow in self._flows_from(self.entry, into_pools=False)
            for step in self.flows[flow]
            if step.type == "pool"
        ]

    @property
    def is_wave(self) -> bool:
        """Whether the entry flow reaches a pool step: a wave workflow."""
        return bool(self.wave_pools())

    def wave_flows(self) -> list[str]:
        """The flows the steps of a wave run walk: the entry flow, its subflows and `call` flows
        outside the pools, and the land flow with its own. Empty for a workflow without a pool."""
        if not self.is_wave:
            return []
        flows = self._flows_from(self.entry, into_pools=False)
        if self.scheduler.land is not None:
            flows += [f for f in self._flows_from(self.scheduler.land, into_pools=False) if f not in flows]
        return flows

    def unit_flows(self, pool: StepSpec) -> list[str]:
        """The flows a unit run of `pool` walks before the land flow: the pool's flow, its subflows
        and `call` flows."""
        assert pool.run is not None
        return self._flows_from(pool.run, into_pools=True)

    def step_outputs(self) -> dict[str, str]:
        """The outputs control steps deliver, `{key: step id}`: the `into:` of every `file-tasks` and
        `parallel` step."""
        return {
            step.into: step.step_id
            for steps in self.flows.values()
            for step in steps
            if step.into
        }

    def rules(self) -> BuiltinRules:
        """The built-in rules this workflow configures (`tasks.blocked_label`, `tasks.conflict_rule`,
        `intake`, `units`)."""
        return BuiltinRules(
            blocked_label=self.tasks.blocked_label,
            intake=self.intake,
            units=self.units,
            conflict_rule=self.tasks.conflict_rule,
        )

    @model_validator(mode="after")
    def _validate_graph(self) -> WorkflowSpec:
        if self.entry not in self.flows:
            raise ValueError(f"entry flow '{self.entry}' not found in flows")
        land = self.scheduler.land
        if land is not None and land not in self.flows:
            raise ValueError(f"scheduler.land flow '{land}' not found in flows")
        if land is not None and land == self.entry:
            raise ValueError(f"scheduler.land must name a flow other than the entry flow '{self.entry}'")
        for flow_name, steps in self.flows.items():
            if not steps:
                raise ValueError(f"flow '{flow_name}' must contain at least one step")
            seen_ids: set[str] = set()
            step_ids = {s.step_id for s in steps}
            for step in steps:
                sid = step.step_id
                if sid in seen_ids:
                    raise ValueError(
                        f"duplicate step id '{sid}' in flow '{flow_name}': give one of the steps an id: of its own"
                    )
                seen_ids.add(sid)
                if step.use and step.use not in self.modules:
                    raise ValueError(
                        f"flow '{flow_name}' references unknown module '{step.use}'"
                    )
                if step.type in {"pool", "subflow"} and step.run and step.run not in self.flows:
                    raise ValueError(
                        f"flow '{flow_name}' step '{sid}' references unknown subflow '{step.run}'"
                    )
                if step.type == "parallel":
                    for name in step.modules or []:
                        if name in seen_ids:
                            raise ValueError(
                                f"flow '{flow_name}' step '{sid}' runs module '{name}' as node "
                                f"'{flow_name}/{name}', which another step of the flow is"
                            )
                        seen_ids.add(name)
                if step.type == "switch":
                    for case_val, target in (step.cases or {}).items():
                        if target not in self.flows:
                            raise ValueError(
                                f"flow '{flow_name}' step '{sid}' case '{case_val}' references unknown flow '{target}'"
                            )
                    if step.default and step.default not in self.flows:
                        raise ValueError(
                            f"flow '{flow_name}' step '{sid}' default references unknown flow '{step.default}'"
                        )
                if step.on_fail and step.on_fail.model_fields_set & _FINDINGS_ONLY:
                    raise ValueError(
                        f"flow '{flow_name}' step '{sid}' on_fail does not take "
                        f"{', '.join(sorted(step.on_fail.model_fields_set & _FINDINGS_ONLY))} "
                        f"(on_findings only)"
                    )
                if step.on_findings and step.on_findings.park:
                    raise ValueError(f"flow '{flow_name}' step '{sid}' on_findings does not take park (on_fail only)")
                for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings)):
                    if not edge:
                        continue
                    if edge.goto and edge.goto not in step_ids:
                        raise ValueError(
                            f"flow '{flow_name}' step '{sid}' {edge_name}.goto '{edge.goto}' "
                            f"must target a step in the same flow"
                        )
                    if edge.call and edge.call not in self.modules and edge.call not in self.flows:
                        raise ValueError(
                            f"flow '{flow_name}' step '{sid}' {edge_name}.call '{edge.call}' "
                            f"is neither a module nor a flow"
                        )
                    if edge.then and edge.then not in step_ids and edge.then not in self.modules:
                        raise ValueError(
                            f"flow '{flow_name}' step '{sid}' {edge_name}.then '{edge.then}' "
                            f"is unknown"
                        )
        self._check_conditions()
        self._check_findings_edges()
        self._check_comment_nodes()
        self._check_wave()
        self._check_output_names()
        self._check_file_tasks()
        self._check_optional_outputs_never_steer()
        self._check_switches()
        self._check_parallels()
        self._check_enum_comparisons()
        return self

    def _flow_modules(self, flows: list[str]) -> dict[str, str]:
        """The modules the steps of `flows` run, as nodes or `call` and `then` targets, each with
        the flow that runs it first."""
        used: dict[str, str] = {}
        for flow in flows:
            for step in self.flows[flow]:
                names = [*step.step_nodes().values()] + [
                    target
                    for edge in (step.on_fail, step.on_findings)
                    if edge is not None
                    for target in (edge.call, edge.then)
                ]
                for name in names:
                    if name and name in self.modules:
                        used.setdefault(name, flow)
        return used

    def _flow_reads(
        self, flows: list[str], prompts: Mapping[str, str | None] | None = None
    ) -> list[tuple[str, str, set[str], str | None, str | None]]:
        """`(flow, what, names, step, module)` of every name the steps of `flows` read: their `when:`, edge and
        `items:` conditions, a `file-tasks` step's `from:` and `labels:` templates, and the templates
        of the commands, `requires:` and prompt paths of the modules they run, and with `prompts`
        (module name to prompt text) their prompt text. `step` names the step that reads them, or
        `module` the module whose text does."""
        reads: list[tuple[str, str, set[str], str | None, str | None]] = []
        for flow in flows:
            for step in self.flows[flow]:
                exprs = [("when", step.when), ("items", step.items)]
                exprs += [
                    (f"{edge_name}.when", edge.when)
                    for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings))
                    if edge is not None
                ]
                if step.from_:
                    exprs.append(("from", step.from_))
                if step.by:
                    exprs.append(("by", step.by))
                for what, expr in exprs:
                    if expr:
                        reads.append((flow, f"step '{step.step_id}' {what}", expression_names(expr), step.step_id, None))
                for label in step.labels or []:
                    names = set(_TEMPLATE_NAME.findall(label))
                    reads.append((flow, f"step '{step.step_id}' labels", names, step.step_id, None))
        for name, flow in self._flow_modules(flows).items():
            mod = self.modules[name]
            texts = [
                ("cmd", mod.cmd),
                ("requires", mod.requires),
                ("prompt", mod.prompt),
                ("resume_prompt", mod.resume_prompt),
            ]
            if prompts is not None and mod.prompt:
                texts.append((f"prompt file '{mod.prompt}'", prompts.get(name)))
            if prompts is not None and mod.resume_prompt:
                texts.append((f"resume_prompt file '{mod.resume_prompt}'", prompts.get(f"{name}:resume")))
            for what, text in texts:
                if text:
                    reads.append((flow, f"module '{name}' {what}", set(_TEMPLATE_NAME.findall(text)), None, name))
        return reads

    def _check_wave(self) -> None:
        """A wave workflow (a pool step reachable from the entry flow, ADR-0005) lands its units
        through `scheduler.land`, runs no pool inside a pool, takes no `scheduler.concurrency`,
        reads no `task.*` or `unit.*` outside a pool's flow, and a pool's flow reads no output of a
        wave step that runs only after the pool."""
        pools = self.wave_pools()
        if not pools:
            if self.scheduler.land_branch is not None:
                wave_refs = [n for n in _TEMPLATE_NAME.findall(self.scheduler.land_branch) if n.split(".", 1)[0] == "wave"]
                if wave_refs:
                    raise ValueError(
                        f"scheduler.land_branch reads {wave_refs[0]}, which only a wave workflow provides"
                    )
            return
        if self.scheduler.concurrency is not None:
            raise ValueError(
                "scheduler.concurrency applies to the scheduler mode; a wave workflow runs as many "
                "units at once as each pool step's concurrency"
            )
        if self.scheduler.land is None:
            raise ValueError(
                "a wave workflow needs scheduler.land: each unit run lands on the wave lane through it, "
                "and the wave lands on its base through it"
            )
        for flow, pool in pools:
            self._check_split(flow, pool)
            for inner in self.unit_flows(pool):
                nested = next((s for s in self.flows[inner] if s.type == "pool"), None)
                if nested is not None:
                    raise ValueError(
                        f"flow '{flow}' pool '{pool.step_id}' runs flow '{inner}', which holds pool "
                        f"'{nested.step_id}'; a wave workflow nests no pools"
                    )
        if any(pool.split is not None for _, pool in pools):
            for flow_name, steps in self.flows.items():
                if any(step.step_id == "split" for step in steps):
                    raise ValueError(
                        f"flow '{flow_name}' has a step 'split': a pool with `split:` runs its unit plan "
                        "as the node '<flow>/split', so no flow of the workflow names a step 'split'"
                    )
        for name in self._flow_modules(self.wave_flows()):
            if PARK_KEY in self.modules[name].outputs:
                raise ValueError(
                    f"module '{name}' declares {PARK_KEY} and runs as a wave step, which has no task to park"
                )
        self._check_pool_items()
        problems = self.wave_read_problems()
        if problems:
            raise ValueError(problems[0])

    def _check_split(self, flow: str, pool: StepSpec) -> None:
        """A pool's `split:` names a module that delivers the output `unit.packages`, required, and
        parks no task: the split runs before any task of the unit has started."""
        if pool.split is None:
            return
        where = f"flow '{flow}' pool '{pool.step_id}' split"
        mod = self.modules.get(pool.split)
        if mod is None:
            raise ValueError(f"{where}: '{pool.split}' is not a module")
        if PLAN_KEY not in mod.outputs:
            raise ValueError(f"{where}: module '{pool.split}' must declare the output {PLAN_KEY}")
        if PLAN_KEY in mod.optional_outputs:
            raise ValueError(f"{where}: module '{pool.split}' declares {PLAN_KEY} optional; a split is required")
        if PARK_KEY in mod.outputs:
            raise ValueError(f"{where}: module '{pool.split}' declares {PARK_KEY}; a split parks no task")

    def wave_read_problems(self, prompts: Mapping[str, str | None] | None = None) -> list[str]:
        """The messages of `wave_read_issues`."""
        return [issue.message for issue in self.wave_read_issues(prompts)]

    def wave_read_issues(self, prompts: Mapping[str, str | None] | None = None) -> list[ReadIssue]:
        """What a wave workflow reads that its side of the wave lacks: a wave step reading `task.*`,
        `unit.*` or `leaf.*`, and a pool's flow reading an output that only a wave step after the
        pool delivers. `prompts` (module name to prompt text, as `dop validate` and `dop run` read
        the prompt files) adds each module's prompt text to its `cmd`, `requires` and prompt path.
        A prompt file that only the land flow runs may read the task: it holds the landing unit
        run's task, and nothing when the wave itself lands. Empty for a workflow without a pool."""
        pools = self.wave_pools()
        if not pools:
            return []
        problems: list[ReadIssue] = []
        entry_modules = self._flow_modules(self._flows_from(self.entry, into_pools=False))
        land_only = set(self._flow_modules(self.wave_flows())) - set(entry_modules)
        step_prompts = {k: v for k, v in (prompts or {}).items() if k.removesuffix(":resume") not in land_only}
        for flow, what, names, step_id, module in self._flow_reads(self.wave_flows(), step_prompts):
            task_names = sorted(n for n in names if n.split(".", 1)[0] in TASK_CONTEXT_NAMES)
            if task_names:
                problems.append(
                    ReadIssue(
                        f"flow '{flow}' {what} reads {task_names[0]}, but a wave step has no task: "
                        "task.* and unit.* are read only inside a pool's flow and in a prompt file only the land "
                        "flow runs; a wave step reads wave.id and wave.units",
                        flow,
                        step_id,
                        module,
                    )
                )
        return problems + self._pool_read_problems(pools, prompts)

    def _pool_read_problems(
        self, pools: list[tuple[str, StepSpec]], prompts: Mapping[str, str | None] | None
    ) -> list[ReadIssue]:
        """A unit run reads the outputs of the wave steps that ended before its pool: each read of a
        pool's flow of an output only a later wave step delivers, naming the step. An output a module
        of the pool's flow or the land flow declares too is no such read."""
        problems: list[ReadIssue] = []
        land = self._flows_from(self.scheduler.land, into_pools=False) if self.scheduler.land else []
        order = self._wave_order()
        for flow, pool in pools:
            index = next(i for i, (f, s) in enumerate(order) if f == flow and s is pool)
            before = self._flow_modules_of([s for _, s in order[:index]])
            after = self._flow_modules_of([s for _, s in order[index + 1 :]])
            unit_side = set(self._flow_modules([*self.unit_flows(pool), *land]))
            before_into = {s.into for _, s in order[:index] if s.into}
            # an output the unit run delivers itself is read from there, whoever else delivers it
            own = {key for name in unit_side for key in self.modules[name].outputs}
            after_into = {
                s.into: s.step_id
                for _, s in order[index + 1 :]
                if s.into and s.into not in before_into
            }
            for read_flow, what, names, read_step, read_module in self._flow_reads(self.unit_flows(pool), prompts):
                for key, step_id in after_into.items():
                    if reads_output(names, key):
                        problems.append(
                            ReadIssue(
                                f"flow '{read_flow}' {what} reads output '{key}' of wave step '{step_id}', "
                                f"which runs only after pool '{pool.step_id}'; a unit run reads the outputs "
                                "of the wave steps that end before its pool",
                                read_flow,
                                read_step,
                                read_module,
                            )
                        )
                for name, step_id in after.items():
                    if name in unit_side or name in before:
                        continue
                    for key in self.modules[name].outputs:
                        if key in ENGINE_DEFINED_OUTPUTS or key in own:
                            continue
                        if any(reads_output(names, alias) for alias in output_aliases(key)):
                            problems.append(
                                ReadIssue(
                                    f"flow '{read_flow}' {what} reads output '{key}' of wave step '{step_id}', "
                                    f"which runs only after pool '{pool.step_id}'; a unit run reads the outputs "
                                    "of the wave steps that end before its pool",
                                    read_flow,
                                    read_step,
                                    read_module,
                                )
                            )
        return problems

    def _wave_order(self) -> list[tuple[str, StepSpec]]:
        """The wave steps of the entry flow and its subflows, each with its flow, in the order a
        wave run reaches them."""
        order: list[tuple[str, StepSpec]] = []

        def walk(flow: str, seen: tuple[str, ...]) -> None:
            if flow in seen:
                return
            for step in self.flows[flow]:
                order.append((flow, step))
                if step.type == "subflow" and step.run:
                    walk(step.run, (*seen, flow))
                for target in step.switch_flows():
                    walk(target, (*seen, flow))

        walk(self.entry, ())
        return order

    def _check_pool_items(self) -> None:
        """A wave pool's `items:` is `wave.units` or names one output that a wave step before the
        pool delivers: a module's declared output, a `file-tasks` step's `into`, or an earlier
        pool's `landed` or `not_landed`."""
        order = self._wave_order()
        for flow, pool in self.wave_pools():
            items = (pool.items or "").strip()
            if items == "wave.units":
                continue
            where = f"flow '{flow}' pool '{pool.step_id}'"
            if not _OUTPUT_NAME.fullmatch(items):
                raise ValueError(
                    f"{where} items: names one output that lists task IDs, or wave.units; got '{items}'"
                )
            index = next((i for i, (f, s) in enumerate(order) if f == flow and s is pool), len(order))
            before = [s for _, s in order[:index]]
            delivered = {key for name in self._flow_modules_of(before) for key in self.modules[name].outputs}
            delivered |= {s.into for s in before if s.type == "file-tasks" and s.into}
            delivered |= {f"{s.step_id}.{k}" for s in before if s.type == "pool" for k in ("landed", "not_landed")}
            if items not in delivered:
                raise ValueError(
                    f"{where} items: {items}, which is no output a wave step before the pool delivers; "
                    "a pool reads wave.units or a declared output of an earlier wave step that lists task IDs"
                )

    def _flow_modules_of(self, steps: list[StepSpec]) -> dict[str, str]:
        """The modules `steps` run, as nodes or `call` and `then` targets, each with its step id."""
        used: dict[str, str] = {}
        for step in steps:
            for name in [*step.step_nodes().values()] + [
                target
                for edge in (step.on_fail, step.on_findings)
                if edge is not None
                for target in (edge.call, edge.then)
            ]:
                if name and name in self.modules:
                    used.setdefault(name, step.step_id)
        return used

    def _check_switches(self) -> None:
        """ADR-0010: every `switch` step's `by` is an enum output declared with an enum by every
        module that declares it, produced by at least one module that may run before the switch;
        every case value belongs to the enum; and every enum value has a case or `default`."""
        enums = enum_outputs(self.modules)
        producers: dict[str, set[str]] = {}
        for name, mod in self.modules.items():
            for key in mod.outputs:
                producers.setdefault(key, set()).add(name)
        order = StepOrder(self)
        for flow_name, steps in self.flows.items():
            start = order.before[flow_name]
            for i, step in enumerate(steps):
                if step.type != "switch" or not step.by:
                    continue
                where = f"flow '{flow_name}' step '{step.step_id}'"
                if step.by not in enums:
                    raise ValueError(
                        f"{where}: switch by '{step.by}' is not an enum output declared with an enum by "
                        "every module that declares it"
                    )
                values = enums[step.by]
                prior = (start or set()) | order.in_flow(flow_name, i)
                mods = producers.get(step.by, set())
                if not (mods & prior):
                    raise ValueError(
                        f"{where}: switch by '{step.by}' has no step before it that runs a module "
                        f"declaring it ({', '.join(sorted(mods))})"
                    )
                cases = step.cases or {}
                unknown = [v for v in cases if v not in values]
                if unknown:
                    shown = ", ".join(values)
                    raise ValueError(
                        f"{where}: switch case '{unknown[0]}' is not among the values of '{step.by}': {shown}"
                    )
                missing = [v for v in values if v not in cases]
                if missing and not step.default:
                    raise ValueError(
                        f"{where}: switch on '{step.by}' leaves value(s) {', '.join(missing)} without a "
                        "case and has no default"
                    )

    def _check_parallels(self) -> None:
        """ADR-0013: every member of a `parallel` step is an agent module with `access: read-only`,
        no two members declare the same output, no member reads an output of another, and `into:`
        names no module output."""
        declared = {key for mod in self.modules.values() for key in mod.outputs}
        for flow_name, steps in self.flows.items():
            for step in steps:
                if step.type != "parallel":
                    continue
                where = f"flow '{flow_name}' step '{step.step_id}'"
                owner: dict[str, str] = {}
                for name in step.modules or []:
                    mod = self.modules.get(name)
                    if mod is None:
                        raise ValueError(f"{where}: '{name}' is not a module")
                    if mod.type != "agent" or mod.access != "read-only":
                        raise ValueError(
                            f"{where}: module '{name}' is no agent module with access: read-only, and a "
                            "parallel step runs no other"
                        )
                    for key in mod.outputs:
                        if key in owner:
                            raise ValueError(
                                f"{where}: modules '{owner[key]}' and '{name}' both declare output '{key}', "
                                "which only one member can deliver"
                            )
                        owner[key] = name
                if step.into in declared:
                    raise ValueError(
                        f"{where}: into: '{step.into}' is an output a module declares; "
                        f"name an output only this step delivers"
                    )
        problems = self.parallel_read_issues()
        if problems:
            raise ValueError(problems[0].message)

    def parallel_read_issues(self, prompts: Mapping[str, str | None] | None = None) -> list[ReadIssue]:
        """Each read by a member of a `parallel` step of an output that another member delivers, from
        the latest values or the history: the members run at the same time, so none may depend on
        another. `prompts` (module name to prompt text) adds each member's prompt text to its
        `requires` and prompt path."""
        issues: list[ReadIssue] = []
        for flow_name, steps in self.flows.items():
            for step in steps:
                if step.type != "parallel":
                    continue
                members = step.modules or []
                for name in members:
                    mod = self.modules[name]
                    texts = [("requires", mod.requires), ("prompt", mod.prompt), ("resume_prompt", mod.resume_prompt)]
                    texts += [("prompt file", (prompts or {}).get(name))]
                    texts += [("resume_prompt file", (prompts or {}).get(f"{name}:resume"))]
                    for what, text in texts:
                        names = set(_TEMPLATE_NAME.findall(text or ""))
                        read = next(
                            (
                                (other, key)
                                for other in members
                                if other != name
                                for key in self.modules[other].outputs
                                if any(reads_output(names, alias) for alias in output_aliases(key))
                            ),
                            None,
                        )
                        if read is not None:
                            issues.append(
                                ReadIssue(
                                    f"flow '{flow_name}' step '{step.step_id}': module '{name}' {what} reads output "
                                    f"'{read[1]}' of module '{read[0]}', which runs at the same time",
                                    flow_name,
                                    step.step_id,
                                    name,
                                )
                            )
        return issues

    def _check_enum_comparisons(self) -> None:
        """A `when:` or edge condition that compares an enum output (`==`, `!=`) to a string literal
        outside its enum is never or always true, so it fails validation, naming the allowed values."""
        allowed = {
            alias: (key, values)
            for key, values in enum_outputs(self.modules).items()
            for alias in output_aliases(key)
        }
        if not allowed:
            return
        for flow_name, steps in self.flows.items():
            for step in steps:
                conds = [("when", step.when)]
                conds += [
                    (f"{edge_name}.when", edge.when)
                    for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings))
                    if edge is not None
                ]
                for what, expr in conds:
                    for clause in (c for part in parse_condition(expr) for c in part):
                        if clause.op not in ("==", "!=") or clause.right is None:
                            continue
                        for side, other in ((clause.left, clause.right), (clause.right, clause.left)):
                            literal = other.literal
                            if side.name not in allowed or other.name is not None or not isinstance(literal, str):
                                continue
                            key, values = allowed[side.name]
                            if literal not in values:
                                shown = ", ".join(values)
                                raise ValueError(
                                    f"flow '{flow_name}' step '{step.step_id}': {what} compares enum output "
                                    f"'{key}' {clause.op} '{literal}', which is not among its values: {shown}"
                                )

    def _check_conditions(self) -> None:
        """Every `when:` and edge condition is within the grammar the engine evaluates
        (`dopflow.conditions`)."""
        for flow_name, steps in self.flows.items():
            for step in steps:
                conds = [("when", step.when)]
                conds += [
                    (f"{edge_name}.when", edge.when)
                    for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings))
                    if edge is not None
                ]
                for what, expr in conds:
                    try:
                        parse_condition(expr)
                    except ConditionError as exc:
                        raise ValueError(
                            f"flow '{flow_name}' step '{step.step_id}': {what} '{expr}' {exc}"
                        ) from None

    def _check_output_names(self) -> None:
        """Every declared output is readable as `{{<key>}}` and `<key>`: its name is dotted
        identifiers, it stays out of the engine's reserved top-level names (but for
        `ENGINE_DEFINED_OUTPUTS`), and no declared output sits inside another (`foo` beside `foo.bar`)."""
        declared: dict[str, str] = {}
        for name, mod in self.modules.items():
            for key in mod.outputs:
                if not _OUTPUT_NAME.fullmatch(key):
                    raise ValueError(
                        f"module '{name}' declares output '{key}': an output name is dot-separated "
                        f"identifiers (letters, digits, '_', '-')"
                    )
                if key.split(".", 1)[0] in RESERVED_PREFIXES and key not in ENGINE_DEFINED_OUTPUTS:
                    raise ValueError(
                        f"module '{name}' declares output '{key}', whose first name '{key.split('.', 1)[0]}' "
                        f"is reserved for the engine's context; rename it (for example '{name}.{key.split('.')[-1]}')"
                    )
                declared.setdefault(key, name)
        for key, sid in self.step_outputs().items():
            if not _OUTPUT_NAME.fullmatch(key) or key.split(".", 1)[0] in RESERVED_PREFIXES:
                raise ValueError(
                    f"step '{sid}' delivers into: '{key}': an output name is dot-separated "
                    f"identifiers outside the engine's reserved names ({', '.join(sorted(RESERVED_PREFIXES))})"
                )
            declared.setdefault(key, f"step '{sid}'")
        for key, name in declared.items():
            parts = key.split(".")
            for i in range(1, len(parts)):
                outer = ".".join(parts[:i])
                if outer in declared:
                    raise ValueError(
                        f"{_owner(declared[outer])} declares output '{outer}' and {_owner(name)} "
                        f"declares output '{key}' inside it; '{outer}' cannot be a value and hold '{key}'"
                    )

    def _check_file_tasks(self) -> None:
        """Each `file-tasks` step reads, as `from:`, a required output a module of an earlier step (or
        of a looping edge before it) declares, without an enum or a shape of its own; every module
        declaring that output gets the shape `task-drafts`. Its `into:` names no module output."""
        order: StepOrder | None = None
        declared = {key for mod in self.modules.values() for key in mod.outputs}
        for flow_name, steps in self.flows.items():
            for i, step in enumerate(steps):
                if step.type != "file-tasks":
                    continue
                order = order or StepOrder(self)
                key, into, sid = step.from_ or "", step.into or "", step.step_id
                where = f"flow '{flow_name}' step '{sid}'"
                start = order.before[flow_name] or set()
                prior = start | order.in_flow(flow_name, i)
                producers = sorted(m for m in prior if key in self.modules[m].outputs)
                if not producers:
                    raise ValueError(
                        f"{where}: from: '{key}' is no output a module of an earlier step declares"
                    )
                for name, mod in self.modules.items():
                    if key not in mod.outputs:
                        continue
                    if key in mod.optional_outputs:
                        raise ValueError(
                            f"{where}: from: '{key}' is optional in module '{name}'; "
                            f"a file-tasks step reads a required output"
                        )
                    if key in mod.output_enums or has_typed_shape(key):
                        raise ValueError(
                            f"{where}: from: '{key}' has a shape of its own in module '{name}', "
                            f"not a list of task drafts"
                        )
                    mod._output_shapes[key] = TASK_DRAFTS
                if into in declared:
                    raise ValueError(
                        f"{where}: into: '{into}' is an output a module declares; "
                        f"name an output only this step delivers"
                    )

    def _check_findings_edges(self) -> None:
        """An `on_findings` loop needs a module that declares a findings output: no other delivers
        findings."""
        for flow_name, steps in self.flows.items():
            for step in steps:
                if step.on_findings is None or not step.use:
                    continue
                if not any(is_findings_key(k) for k in self.modules[step.use].outputs):
                    raise ValueError(
                        f"flow '{flow_name}' step '{step.step_id}': on_findings needs a findings output, but "
                        f"module '{step.use}' declares none; add `outputs: [review.findings]` to it"
                    )

    def _check_comment_nodes(self) -> None:
        nodes = {s.step_id for steps in self.flows.values() for s in steps} | set(self.modules)
        for entry in self.tasks.comments:
            if entry.node not in nodes:
                raise ValueError(f"tasks.comments node '{entry.node}' is no step or module of the workflow")

    def _check_optional_outputs_never_steer(self) -> None:
        """ADR-0003: no `when:`, pool `items:`, edge condition or findings loop (its stop on no
        blocking finding and its stagnation check) reads an output some module declares optional."""
        optional = {k: name for name, mod in self.modules.items() for k in mod.optional_outputs}
        if not optional:
            return

        def fail(flow: str, sid: str, what: str, key: str, alias: str | None = None) -> None:
            under = f" as '{alias}'" if alias and alias != key else ""
            raise ValueError(
                f"flow '{flow}' step '{sid}': {what} reads optional output '{key}' of module "
                f"'{optional[key]}'{under}; an optional output never steers (ADR-0003), so declare it required"
            )

        for flow_name, steps in self.flows.items():
            for step in steps:
                sid = step.step_id
                reads = [("when", step.when), ("items", step.items), ("by", step.by)]
                reads += [
                    (f"{edge_name}.when", edge.when)
                    for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings))
                    if edge is not None
                ]
                for what, expr in reads:
                    names = expression_names(expr)
                    for key in optional:
                        for alias in output_aliases(key):
                            if reads_output(names, alias):
                                fail(flow_name, sid, what, key, alias)
                if step.on_findings is not None and step.use:
                    findings = next((k for k in self.modules[step.use].outputs if is_findings_key(k)), None)
                    if findings in optional:
                        fail(flow_name, sid, "the on_findings loop", findings)


# ------------------------------------------------------------------ policy.yaml


def _fraction(v: Any) -> float:
    """A quota threshold as a fraction; a value above 1 reads as a percentage."""
    n = float(v)
    if n <= 0:
        raise ValueError("threshold must be > 0")
    if n > 1:
        n = n / 100.0
    if n > 1:
        raise ValueError("threshold must be <= 100%")
    return n


class StopOverride(BaseModel):
    """Thresholds that replace those of `stop_at` until a point in time. A date includes that whole
    day; a date, and a time without offset, are local time. A window it does not name keeps the
    threshold it has otherwise."""

    model_config = ConfigDict(extra="forbid")

    until: date | datetime
    five_hour: float | None = None
    seven_day: float | None = None

    @field_validator("until", mode="before")
    @classmethod
    def _keep_the_time_of_day(cls, v: Any) -> Any:
        # pydantic reads a midnight time as a date, which would add the whole day
        return datetime.fromisoformat(v) if isinstance(v, str) and len(v) > len("2026-01-01") else v

    @field_validator("five_hour", "seven_day", mode="before")
    @classmethod
    def _normalize_fraction(cls, v: Any) -> float | None:
        return None if v is None else _fraction(v)

    @model_validator(mode="after")
    def _names_a_window(self) -> StopOverride:
        if self.five_hour is None and self.seven_day is None:
            raise ValueError("an override names five_hour, seven_day or both")
        return self

    def ends_at(self) -> float:
        """The first moment (epoch seconds) at which the override no longer applies."""
        if isinstance(self.until, datetime):
            return self.until.timestamp()
        return datetime.combine(self.until + timedelta(days=1), datetime.min.time()).timestamp()


class StopThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    five_hour: float = 0.92
    seven_day: float = 0.92
    overrides: list[StopOverride] = Field(default_factory=list)

    @field_validator("five_hour", "seven_day", mode="before")
    @classmethod
    def _normalize_fraction(cls, v: Any) -> float:
        return _fraction(v)

    def at(self, now_s: float) -> tuple[float, float]:
        """The `(five_hour, seven_day)` thresholds that apply at `now_s`: the base ones, replaced by
        every override that has not ended, a later entry over an earlier one."""
        five_hour, seven_day = self.five_hour, self.seven_day
        for override in self.overrides:
            if now_s >= override.ends_at():
                continue
            if override.five_hour is not None:
                five_hour = override.five_hour
            if override.seven_day is not None:
                seven_day = override.seven_day
        return five_hour, seven_day


STOP_AT_WINDOWS = {"5h": "five_hour", "five_hour": "five_hour", "7d": "seven_day", "seven_day": "seven_day"}


class StopAtOverride(BaseModel):
    """Thresholds one `--stop-at` entry sets for an account in one run. They replace the account's
    `stop_at` thresholds, its time-limited overrides included, for the windows they name; a window
    they do not name keeps the threshold it has otherwise."""

    model_config = ConfigDict(extra="forbid")

    five_hour: float | None = None
    seven_day: float | None = None

    @field_validator("five_hour", "seven_day", mode="before")
    @classmethod
    def _normalize_fraction(cls, v: Any) -> float | None:
        return None if v is None else _fraction(v)

    def apply(self, thresholds: StopThresholds) -> StopThresholds:
        """`thresholds` with the windows this entry names replaced, for every point in time."""
        replaced = {k: v for k, v in (("five_hour", self.five_hour), ("seven_day", self.seven_day)) if v is not None}
        overrides = [o.model_copy(update=dict.fromkeys(replaced)) for o in thresholds.overrides]
        return thresholds.model_copy(
            update={
                **replaced,
                "overrides": [o for o in overrides if o.five_hour is not None or o.seven_day is not None],
            }
        )

    def describe(self) -> str:
        """The entry as `5h:<pct>,7d:<pct>`, the windows it names only."""
        parts = [(label, v) for label, v in (("5h", self.five_hour), ("7d", self.seven_day)) if v is not None]
        return ",".join(f"{label}:{round(v * 100, 2):g}%" for label, v in parts)


class ModelPrice(BaseModel):
    """A model's price in US dollars per million tokens. Thinking tokens are part of the output and
    cost the output price unless `thinking` sets one of their own. Cache-write tokens cost the
    `input` price unless `cache_write` sets one of their own."""

    model_config = ConfigDict(extra="forbid")

    input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)
    cache_read: float = Field(ge=0, allow_inf_nan=False)
    cache_write: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    thinking: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @field_validator("input", "output", "cache_read", "cache_write", "thinking", mode="before")
    @classmethod
    def _number(cls, v: Any) -> Any:
        if v is not None and (isinstance(v, bool) or not isinstance(v, int | float)):
            raise ValueError("price must be a number of US dollars per million tokens")
        return v

    def estimate(self, usage: TokenUsage) -> float:
        """The estimated dollar cost of `usage` at this price."""
        thinking = min(usage.thinking, usage.output) if self.thinking is not None else 0
        cache_write_price = self.cache_write if self.cache_write is not None else self.input
        dollars = (
            usage.input * self.input
            + (usage.output - thinking) * self.output
            + thinking * (self.thinking or 0.0)
            + usage.cache_read * self.cache_read
            + usage.cache_write * cache_write_price
        )
        return round(dollars / 1_000_000, 6)


class ModelEntry(BaseModel):
    """A model of an account with the effort its sessions run at, written `{model, effort}`."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1)
    effort: str | None = Field(default=None, min_length=1)


def _model_entry(value: Any, *path: str) -> Any:
    """A mapping with a `model` or `effort` key is one model entry, any other a tier map; `path`
    is where the entry sits below `models`, so an error names it."""
    if isinstance(value, Mapping) and ("model" in value or "effort" in value):
        try:
            return ModelEntry.model_validate(value)
        except ValidationError as exc:
            errors: list[Any] = [{**error, "loc": (*path, *error["loc"])} for error in exc.errors()]
            raise ValidationError.from_exception_data(exc.title, errors) from None
    return value


class AccountSpec(BaseModel):
    """Billable access to a runner (a subscription or an API key): its models, concurrency and quotas."""

    model_config = ConfigDict(extra="forbid")

    harness: str
    # billing mode: "api" treats a runner-reported dollar cost as measured (`cost_usd`);
    # "subscription" records any dollar figure as an API-equivalent estimate (`cost_usd_estimated`)
    billing: Literal["api", "subscription"] = "api"
    # true: an automatic route takes the account only when the run allows its harness
    # (`dop run --allow-harness`); `--harness` runs it in any case
    opt_in: bool = False
    quota_bucket: str | None = None
    max_concurrent: int | None = Field(default=None, ge=1)
    stop_at: StopThresholds = Field(default_factory=StopThresholds)
    # route kind -> tier -> model, as a node requests them (`llm(review:standard)`); a kind that
    # names one model instead of a tier map runs it for every tier and for a node without tier.
    # A model is a name or a `ModelEntry`, so `model` and `effort` are no tier names
    models: dict[str, str | ModelEntry | dict[str, str | ModelEntry]] = Field(default_factory=dict)
    # model -> price: the estimate of a session whose runner reports tokens but no dollar cost
    prices: dict[str, ModelPrice] = Field(default_factory=dict)
    # settings files and hooks its harness merges into each session's settings (`merges_settings`);
    # `load_policy` resolves a relative path against the policy file's directory
    settings: list[str] = Field(default_factory=list)
    hooks: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)

    @field_validator("models", mode="before")
    @classmethod
    def _model_entries(cls, models: Any) -> Any:
        if not isinstance(models, Mapping):
            return models
        read: dict[Any, Any] = {}
        for kind, value in models.items():
            value = _model_entry(value, str(kind))
            if isinstance(value, Mapping):
                value = {tier: _model_entry(entry, str(kind), str(tier)) for tier, entry in value.items()}
            read[kind] = value
        return read

    @field_validator("settings")
    @classmethod
    def _expand_home(cls, paths: list[str]) -> list[str]:
        return [str(Path(p).expanduser()) for p in paths]

    def entry_of(self, kind: str, tier: str | None) -> ModelEntry | None:
        """The entry of `models[kind][tier]`; None when the account declares none. A kind that
        names one model runs it for every tier and for no tier; a tier map has no entry for a node
        without tier."""
        value = self.models.get(kind)
        if isinstance(value, dict):
            value = value.get(tier) if tier is not None else None
        return ModelEntry(model=value) if isinstance(value, str) else value

    def model_of(self, kind: str, tier: str | None) -> str | None:
        """The model name of `entry_of(kind, tier)`."""
        entry = self.entry_of(kind, tier)
        return entry.model if entry else None

    def effort_of(self, kind: str, tier: str | None) -> str | None:
        """The effort of `entry_of(kind, tier)`."""
        entry = self.entry_of(kind, tier)
        return entry.effort if entry else None

    def extra_settings(self) -> list[str]:
        """What the account adds to its sessions' settings, as `dop plan` shows it: each settings
        file, then `hooks: <event>, …` when it names hooks."""
        return [*self.settings, *([f"hooks: {', '.join(self.hooks)}"] if self.hooks else [])]

    def price_of(self, *models: str | None) -> ModelPrice | None:
        """The price of the first of `models` that has one."""
        return next((self.prices[m] for m in models if m and m in self.prices), None)


class ExperimentArmSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str = ""
    pool: str | None = Field(default=None, exclude=True)  # deprecated name of `account`
    flow: str | None = None
    model: str | None = None
    weight: int = Field(default=50, ge=1)


class ExperimentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    hypothesis: str | None = None
    applies_to: str
    assign_by: Literal["hash(task.id)", "hash(unit.id)"] = "hash(task.id)"  # hash(unit.id): deprecated
    min_samples_per_arm: int = Field(default=10, ge=1)
    metrics: list[str] = Field(default_factory=list)
    on_limit: Literal["fallback", "wait"] = "fallback"
    arms: dict[str, ExperimentArmSpec]

    @model_validator(mode="after")
    def _check_arms(self) -> ExperimentSpec:
        if len(self.arms) < 2:
            raise ValueError("experiment must define at least 2 arms")
        return self


class RouteBranch(BaseModel):
    """Accounts in list order, an optional preference, an optional `on_busy` and optional `fallback`
    accounts for an `after:` branch of a route; a None `prefer` or `on_busy` takes the parent
    route's, else that of `policy`."""

    model_config = ConfigDict(extra="forbid")

    accounts: list[str]
    prefer: Prefer | None = None
    on_busy: OnBusy | None = None
    fallback: list[str] = Field(default_factory=list)


class RouteSpec(BaseModel):
    """A route's accounts in list order, its preference (None takes `policy.prefer`), what it does
    while a preferred account has no free slot (`on_busy`, None takes `policy.on_busy`), optional
    `fallback` accounts used once every primary account is blocked (with `on_busy: fallback` also
    while they have no free slot), and optional `after` branches keyed by the account that ran the
    preceding agent node of another route kind in the same run."""

    model_config = ConfigDict(extra="forbid")

    accounts: list[str]
    prefer: Prefer | None = None
    on_busy: OnBusy | None = None
    fallback: list[str] = Field(default_factory=list)
    after: dict[str, RouteBranch] = Field(default_factory=dict)

    @field_validator("after", mode="before")
    @classmethod
    def _after_lists(cls, after: Any) -> Any:
        """An `after` entry given as a list of accounts reads as `{accounts: <list>}`."""
        if not isinstance(after, Mapping):
            return after
        return {key: {"accounts": value} if isinstance(value, list) else value for key, value in after.items()}

    def all_accounts(self) -> list[str]:
        """Every account listed on the route, its `fallback`, or any of its `after` branches, in order without duplicates."""
        seen: list[str] = []
        for name in (*self.accounts, *self.fallback):
            if name not in seen:
                seen.append(name)
        for branch in self.after.values():
            for name in (*branch.accounts, *branch.fallback):
                if name not in seen:
                    seen.append(name)
        return seen


ALL_ROUTES = "*"
"""The `--route` key that stands for every route."""


class RouteOverrideEntry(BaseModel):
    """Accounts in list order and an optional preference for one `--route` CLI override entry."""

    model_config = ConfigDict(extra="forbid")

    accounts: list[str]
    prefer: Prefer | None = None


class RouteOverride(BaseModel):
    """What `dop run --prefer`, `--route`, `--allow-harness`, `--stop-at` and `--on-busy` change in
    policy.yaml for one run:
    `prefer` replaces `policy.prefer` and every route's own `prefer`; `routes` replaces the
    accounts, and with a `prefer` the preference, of the route under that key; a `<kind>` key
    stands for every route of its kind (`<kind>` and each `<kind>:<tier>`) and `*` for every route.
    A `<kind>:<tier>` key wins over its `<kind>`, and both win over `*`; a `prefer` on a `routes`
    entry wins over `prefer`. `allow_harnesses` lets the routes take the `opt_in` accounts of those harnesses.
    `stop_at` replaces the `stop_at` thresholds of an account (key `*`: of every account; an
    account's own entry over `*`) for the windows an entry names. `on_busy` replaces
    `policy.on_busy` and every route's own `on_busy`."""

    model_config = ConfigDict(extra="forbid")

    prefer: Prefer | None = None
    routes: dict[str, RouteOverrideEntry] = Field(default_factory=dict)
    allow_harnesses: list[str] = Field(default_factory=list)
    stop_at: dict[str, StopAtOverride] = Field(default_factory=dict)
    on_busy: OnBusy | None = None

    @classmethod
    def parse(
        cls,
        policy: PolicySpec,
        *,
        prefer: str | None = None,
        routes: list[str] | None = None,
        allow_harnesses: list[str] | None = None,
        stop_at: list[str] | None = None,
        on_busy: str | None = None,
    ) -> RouteOverride:
        """The override `--prefer`, the `--route <key>=<accounts>[:<prefer>]` values, the
        `--allow-harness` names, the `--stop-at <account>=<thresholds>` values and `--on-busy` give,
        checked against `policy`: every account exists, and every allowed harness has an `opt_in` account.
        A value that fails raises ValueError naming the allowed ones."""
        allowed_prefer = ", ".join(get_args(Prefer))
        if prefer is not None and prefer not in get_args(Prefer):
            raise ValueError(f"--prefer: unknown value '{prefer}' (allowed: {allowed_prefer})")
        if on_busy is not None and on_busy not in get_args(OnBusy):
            raise ValueError(f"--on-busy: unknown value '{on_busy}' (allowed: {', '.join(get_args(OnBusy))})")
        held_back = sorted({a.harness for a in policy.accounts.values() if a.opt_in})
        allowed: list[str] = []
        for harness in allow_harnesses or []:
            if harness not in held_back:
                raise ValueError(
                    f"--allow-harness: no account on the harness '{harness}' is opt_in "
                    f"(harnesses with opt_in accounts: {', '.join(held_back) or 'none'})"
                )
            if harness not in allowed:
                allowed.append(harness)
        entries: dict[str, RouteOverrideEntry] = {}
        for raw in routes or []:
            key, sep, value = raw.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not key or not value:
                raise ValueError(
                    f"--route: '{raw}' is not <key>=<accounts>[:<prefer>] "
                    f"(accounts separated by commas, key '{ALL_ROUTES}' for every route)"
                )
            names_text, colon, route_prefer = value.rpartition(":")
            if not colon:
                names_text, route_prefer = value, ""
            names = [n.strip() for n in names_text.split(",")]
            if not all(names):
                raise ValueError(f"--route: '{raw}' names an empty account (accounts: {', '.join(policy.accounts)})")
            if colon and route_prefer.strip() not in get_args(Prefer):
                raise ValueError(
                    f"--route: '{raw}' has the unknown prefer '{route_prefer.strip()}' (allowed: {allowed_prefer})"
                )
            for name in names:
                account = policy.accounts.get(name)
                if account is None:
                    raise ValueError(
                        f"--route: '{raw}' names the unknown account '{name}' (accounts: {', '.join(policy.accounts)})"
                    )
            if key in entries:
                raise ValueError(f"--route: the key '{key}' is given twice")
            entries[key] = RouteOverrideEntry(
                accounts=names, prefer=cast(Prefer, route_prefer.strip()) if colon else None
            )
        limits: dict[str, StopAtOverride] = {}
        for raw in stop_at or []:
            name, limit = _parse_stop_at(policy, raw)
            if name in limits:
                raise ValueError(f"--stop-at: the account '{name}' is given twice")
            limits[name] = limit
        return cls(
            prefer=cast(Prefer | None, prefer),
            routes=entries,
            allow_harnesses=allowed,
            stop_at=limits,
            on_busy=cast(OnBusy | None, on_busy),
        )

    def stop_at_of(self, account: str) -> StopAtOverride | None:
        """The thresholds `--stop-at` sets for `account`: its own entry over the `*` entry, window
        by window; None when neither names it."""
        every, own = self.stop_at.get(ALL_ROUTES), self.stop_at.get(account)
        if every is None or own is None:
            return own or every
        return StopAtOverride(
            five_hour=own.five_hour if own.five_hour is not None else every.five_hour,
            seven_day=own.seven_day if own.seven_day is not None else every.seven_day,
        )

    def describe(self) -> str:
        """The override as one line of the options that give it."""
        parts = [f"--prefer {self.prefer}"] if self.prefer else []
        for key, route in self.routes.items():
            parts.append(f"--route {key}={','.join(route.accounts)}{':' + route.prefer if route.prefer else ''}")
        parts.extend(f"--allow-harness {harness}" for harness in self.allow_harnesses)
        parts.extend(f"--stop-at {account}={limit.describe()}" for account, limit in self.stop_at.items())
        if self.on_busy:
            parts.append(f"--on-busy {self.on_busy}")
        return " ".join(parts)


_STOP_AT_FORM = "<account>=<percent> or <account>=<window>:<percent>[,<window>:<percent>] (windows 5h, 7d; account * for every account)"


def _parse_stop_at(policy: PolicySpec, raw: str) -> tuple[str, StopAtOverride]:
    """One `--stop-at` value, checked against `policy`: the account and the thresholds it sets."""
    key, sep, value = raw.partition("=")
    key, value = key.strip(), value.strip()
    if not sep or not key or not value:
        raise ValueError(f"--stop-at: '{raw}' is not {_STOP_AT_FORM}")
    if key != ALL_ROUTES and key not in policy.accounts:
        raise ValueError(
            f"--stop-at: '{raw}' names the unknown account '{key}' (accounts: {', '.join(policy.accounts)})"
        )
    windows: dict[str, str] = {}
    for part in value.split(","):
        window, colon, percent = part.strip().rpartition(":")
        names = ["five_hour", "seven_day"] if not colon else [STOP_AT_WINDOWS.get(window.strip().lower(), "")]
        if not all(names):
            raise ValueError(f"--stop-at: '{raw}' names the unknown window '{window.strip()}' (windows: 5h, 7d)")
        for name in names:
            if name in windows:
                raise ValueError(f"--stop-at: '{raw}' sets the window {name} twice")
            windows[name] = percent.strip().removesuffix("%").strip()
    try:
        return key, StopAtOverride.model_validate(windows)
    except ValidationError as exc:
        reason = "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())
        raise ValueError(f"--stop-at: '{raw}': {reason} ({_STOP_AT_FORM})") from None


class NoRoute(ValueError):
    """No route of the policy covers a request; the message says which kind and tier."""


DEFAULT_RUNS = "{repo}/.dopflow/runs"
DEFAULT_WORKTREES = "{repo}/.dopflow/worktrees"
DEFAULT_FEEDBACK = "{repo}/docs/evaluations/feedback.jsonl"
DEFAULT_FINDINGS = "{repo}/.dopflow/findings.jsonl"
DEFAULT_EVALUATIONS = "{repo}/docs/evaluations"
DEFAULT_EXPECTATIONS = "{checkout}/.dopflow/expectations"
DEFAULT_AUDIT = "{repo}/.dopflow/audit"
DEFAULT_AUDIT_CHECKS = "{repo}/.dopflow/audit/checks"
REPO_PLACEHOLDER = "{repo}"
CHECKOUT_PLACEHOLDER = "{checkout}"


class PathsSpec(BaseModel):
    """`paths:` of `policy.yaml`: where dopflow keeps its runtime directories, records and versioned
    files on this machine.

    A value may contain `{repo}` (the repository's main checkout) or `{checkout}` (the root of the
    checkout `dop` runs in; see `dopflow.paths`)."""

    model_config = ConfigDict(extra="forbid")

    runs: str = DEFAULT_RUNS
    worktrees: str = DEFAULT_WORKTREES
    feedback: str = DEFAULT_FEEDBACK
    findings: str = DEFAULT_FINDINGS
    evaluations: str = DEFAULT_EVALUATIONS
    expectations: str = DEFAULT_EXPECTATIONS
    audit: str = DEFAULT_AUDIT
    audit_checks: str = DEFAULT_AUDIT_CHECKS


class AuditSpec(BaseModel):
    """`audit:` of `policy.yaml`: how `dop skill-audit` reads the skill audit rows.

    `renames` maps an old skill name to its new one, so old rows count under the new name and their
    clusters stay together. `exempt_categories` are categories (names or `fnmatch` patterns such as
    `review.*`) that never form an open cluster."""

    model_config = ConfigDict(extra="forbid")

    renames: dict[str, str] = Field(default_factory=dict)
    exempt_categories: list[str] = Field(default_factory=list)


class PolicyOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prefer: Prefer = "least-busy"
    # while a route's preferred account with quota left has no free slot: wait for a slot, or go on
    # to the later accounts and the route's `fallback`
    on_busy: OnBusy = "wait"
    # deprecated: true reads as `prefer: least-busy`, false as `prefer: order`
    spread_across_subscriptions: bool | None = Field(default=None, exclude=True)
    wait_for_reset_up_to_min: int = Field(default=20, ge=0)
    # how often one node attempt continues after its session ended on an account limit
    limit_retries: int = Field(default=3, ge=1)
    # a running agent or exec step that writes nothing to its log for longer is reported; 0: never
    silent_step_after_min: int = Field(default=20, ge=0)


DEFAULT_CREDENTIAL_VARIABLES: tuple[str, ...] = (
    "SSH_AUTH_SOCK",
    "SSH_ASKPASS",
    "GIT_ASKPASS",
    "GH_TOKEN",
    "GITHUB_TOKEN",
)


ReadOnlyMode = Literal["lane", "disposable-checkout"]


class EnforcementSpec(BaseModel):
    """How this machine enforces node access levels (ADR-0001 P4: opt-in, per machine).

    `sandbox` names a provider registered under the entry_points group `dopflow.sandboxes`;
    `none` enforces nothing and changes nothing in the environment. `isolate_credentials` runs
    every node below `lane-push`, agent session or exec node, without push credentials: its
    environment lacks the `credential_variables` and git's credential helpers are disabled for it.
    `lane-push` nodes keep their credentials, so they can push. `read_only: disposable-checkout`
    runs every read-only node in a throwaway checkout of its lane, built by the workspace provider
    from a snapshot of the lane and removed after the attempt, so its writes never reach the lane;
    `lane` runs it in the lane itself.
    """

    model_config = ConfigDict(extra="forbid")

    sandbox: str = "none"
    isolate_credentials: bool = False
    read_only: ReadOnlyMode = "lane"
    credential_variables: list[str] = Field(default_factory=lambda: list(DEFAULT_CREDENTIAL_VARIABLES))

    @field_validator("sandbox")
    @classmethod
    def _known_sandbox(cls, value: str, info: ValidationInfo) -> str:
        from dopflow.sandboxes import available_sandboxes

        installed = available_sandboxes()
        if value not in installed and not _plugins_unchecked(info):
            raise ValueError(
                f"unknown sandbox provider '{value}' (installed: {', '.join(installed)})"
            )
        return value

    def withheld_credentials(self) -> list[str] | None:
        """The variables nodes below lane-push run without, or None when credentials are not isolated."""
        return list(self.credential_variables) if self.isolate_credentials else None


def _task_route_key(key: str) -> str:
    """A route key with the deprecated kind `unit` (`unit`, `unit:<tier>`) under its name `task`."""
    kind, sep, tier = key.partition(":")
    return f"task{sep}{tier}" if kind == "unit" else key


class PolicySpec(BaseModel):
    """Root schema of ~/.config/dop/policy.yaml (falling back to ~/.config/dopflow/policy.yaml)."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    accounts: dict[str, AccountSpec] = Field(default_factory=dict)
    pools: dict[str, AccountSpec] | None = Field(default=None, exclude=True)  # deprecated name of `accounts`
    routes: dict[str, RouteSpec] = Field(default_factory=dict)
    experiments: dict[str, ExperimentSpec] = Field(default_factory=dict)
    policy: PolicyOptions = Field(default_factory=PolicyOptions)
    enforcement: EnforcementSpec = Field(default_factory=EnforcementSpec)
    paths: PathsSpec = Field(default_factory=PathsSpec)
    audit: AuditSpec = Field(default_factory=AuditSpec)
    # notifiers registered under the entry_points group `dopflow.notifiers`, in the order they receive events
    notifiers: list[str] = Field(default_factory=list)
    locks: dict[str, Annotated[int, Field(ge=1, strict=True)]] = Field(default_factory=dict)
    # external command-bursting configuration (read by dop-burst, ignored by dopflow)
    burst: dict[str, Any] | None = None
    # external PM agent configuration (read by dopflow-pm, ignored by dopflow)
    pm: dict[str, Any] | None = None

    @field_validator("notifiers")
    @classmethod
    def _known_notifiers(cls, names: list[str], info: ValidationInfo) -> list[str]:
        from dopflow.notifiers import available_notifiers

        installed = available_notifiers()
        for name in names:
            if name not in installed and not _plugins_unchecked(info):
                raise ValueError(f"unknown notifier '{name}' (installed: {', '.join(installed) or 'none'})")
        return names

    @field_validator("routes", mode="before")
    @classmethod
    def _route_lists(cls, routes: Any) -> Any:
        """A route given as a list of accounts reads as `{accounts: <list>}`: `policy.prefer` applies."""
        if not isinstance(routes, Mapping):
            return routes
        return {key: {"accounts": value} if isinstance(value, list) else value for key, value in routes.items()}

    _deprecated_terms: list[tuple[str, str, str]] = PrivateAttr(default_factory=list)
    # the bytes `load_policy` parsed this spec from; None for a spec built in code
    _source: bytes | None = PrivateAttr(default=None)

    @property
    def deprecated_terms(self) -> list[tuple[str, str, str]]:
        """`(old, new, where)` of each deprecated term the policy used; it reads as the new term."""
        return self._deprecated_terms

    @property
    def source(self) -> bytes | None:
        """The policy text this spec was parsed from, as read; None for a spec built in code."""
        return self._source

    def _rename_deprecated(self) -> None:
        """Read `pools:` and an arm's `pool:` as `accounts:` and `account:`, and `unit` route keys,
        `applies_to` and `hash(unit.id)` as their `task` names, in memory only: the policy file
        stays as the user wrote it. `policy.spread_across_subscriptions` reads as `policy.prefer`:
        true as `least-busy`, false as `order`. A file holding both the old and the new key is
        rejected."""
        spread = self.policy.spread_across_subscriptions
        if spread is not None:
            if "prefer" in self.policy.model_fields_set:
                raise ValueError(
                    "policy holds both prefer: and spread_across_subscriptions:; keep prefer: only"
                )
            self.policy.prefer = "least-busy" if spread else "order"
            self.policy.spread_across_subscriptions = None
            self._deprecated_terms.append(
                (
                    f"spread_across_subscriptions: {str(spread).lower()}",
                    f"prefer: {self.policy.prefer}",
                    "policy: of policy.yaml",
                )
            )
        if self.pools is not None:
            if "accounts" in self.model_fields_set:
                raise ValueError("policy holds both accounts: and pools:; keep accounts: only")
            self.accounts = self.pools
            self.pools = None
            self._deprecated_terms.append(("pools:", "accounts:", "policy.yaml"))
        for key in list(self.routes):
            new = _task_route_key(key)
            if new != key:
                accounts = self.routes.pop(key)
                self.routes.setdefault(new, accounts)
                self._deprecated_terms.append((f"route key {key}", new, "routes: of policy.yaml"))
        for name, exp in self.experiments.items():
            for arm_name, arm in exp.arms.items():
                if arm.pool is None:
                    continue
                if "account" in arm.model_fields_set:
                    raise ValueError(
                        f"experiment '{name}' arm '{arm_name}' holds both account: and pool:; keep account: only"
                    )
                arm.account = arm.pool
                arm.pool = None
                self._deprecated_terms.append(
                    ("pool:", "account:", f"arm {arm_name} of experiment {name} of policy.yaml")
                )
            new = _task_route_key(exp.applies_to)
            if new != exp.applies_to:
                self._deprecated_terms.append(
                    (f"applies_to: {exp.applies_to}", new, f"experiment {name} of policy.yaml")
                )
                exp.applies_to = new
            if exp.assign_by == "hash(unit.id)":
                self._deprecated_terms.append(
                    ("assign_by: hash(unit.id)", "hash(task.id)", f"experiment {name} of policy.yaml")
                )
                exp.assign_by = "hash(task.id)"

    def tiers(self) -> set[str]:
        """The tiers the policy knows: the tier of every `<kind>:<tier>` route key and every tier
        an account's `models[kind]` names. The core knows no tier name beyond these."""
        found = {key.split(":", 1)[1] for key in self.routes if ":" in key}
        for account in self.accounts.values():
            for by_tier in account.models.values():
                if isinstance(by_tier, dict):
                    found.update(by_tier)
        return found

    def route_for(self, kind: str, tier: str | None) -> tuple[list[str], Prefer]:
        """The accounts and the preference of the first route that exists of `<kind>:<tier>` (with
        a tier) and `<kind>`, the latter covering every tier of its kind. A kind with no route at
        all takes every account in declaration order. A route without `prefer` takes
        `policy.prefer`.

        Raises:
            NoRoute: the policy routes the kind, but no route covers the tier, or the node has no tier
                and the policy declares no `<kind>` route.
        """
        for key in (f"{kind}:{tier}" if tier else None, kind):
            if key and key in self.routes:
                route = self.routes[key]
                return list(route.accounts), route.prefer or self.policy.prefer
        if not any(key == kind or key.startswith(f"{kind}:") for key in self.routes):
            return list(self.accounts), self.policy.prefer
        declared = ", ".join(f"'{key}'" for key in self.routes if key == kind or key.startswith(f"{kind}:"))
        what = f"tier '{tier}'" if tier else "no tier"
        raise NoRoute(f"no route covers {what} of kind '{kind}' (the policy declares {declared})")

    def route_accounts_for(self, kind: str, tier: str | None) -> list[str]:
        """Every account that may run a request of `(kind, tier)`, including the route's `after` branches.

        Raises:
            NoRoute: the policy routes the kind, but no route covers the tier, or the node has no tier
                and the policy declares no `<kind>` route.
        """
        for key in (f"{kind}:{tier}" if tier else None, kind):
            if key and key in self.routes:
                return self.routes[key].all_accounts()
        accounts, _ = self.route_for(kind, tier)
        return accounts

    @model_validator(mode="after")
    def _validate_policy(self) -> PolicySpec:
        self._rename_deprecated()
        if not self.accounts and (self.routes or self.experiments):
            raise ValueError("policy must define at least one account under accounts:")
        route_tiers = {key.split(":", 1)[1] for key in self.routes if ":" in key}
        for account_name, spec in self.accounts.items():
            for key, value in spec.models.items():
                if isinstance(value, str | ModelEntry) and key in route_tiers:
                    name = value if isinstance(value, str) else value.model
                    raise ValueError(
                        f"account '{account_name}': models.{key} is a tier of the routes, but models is keyed by "
                        f"route kind, then tier: write `models: {{<kind>: {{{key}: {name}}}}}`"
                    )
        for route_key, route in self.routes.items():
            account_names = route.accounts
            if not account_names:
                raise ValueError(f"route '{route_key}' must list at least one account")
            for name in account_names:
                account = self.accounts.get(name)
                if not account:
                    raise ValueError(f"route '{route_key}' references unknown account '{name}'")
            for name in route.fallback:
                if name not in self.accounts:
                    raise ValueError(f"route '{route_key}' fallback references unknown account '{name}'")
            for prev_account, branch in route.after.items():
                if prev_account not in self.accounts:
                    raise ValueError(f"route '{route_key}' after references unknown account '{prev_account}'")
                if not branch.accounts:
                    raise ValueError(f"route '{route_key}' after '{prev_account}' must list at least one account")
                for name in branch.accounts:
                    if name not in self.accounts:
                        raise ValueError(
                            f"route '{route_key}' after '{prev_account}' references unknown account '{name}'"
                        )
                for name in branch.fallback:
                    if name not in self.accounts:
                        raise ValueError(
                            f"route '{route_key}' after '{prev_account}' fallback references unknown account '{name}'"
                        )
        for exp_name, exp in self.experiments.items():
            for arm_name, arm in exp.arms.items():
                if not arm.account:
                    raise ValueError(f"experiment '{exp_name}' arm '{arm_name}' must name an account")
                account = self.accounts.get(arm.account)
                if not account:
                    raise ValueError(
                        f"experiment '{exp_name}' arm '{arm_name}' references unknown account '{arm.account}'"
                    )
                if account.opt_in:
                    raise ValueError(
                        f"experiment '{exp_name}' arm '{arm_name}': account '{arm.account}' is opt_in, "
                        f"which no experiment arm targets"
                    )
        for lock_name in self.locks:
            if not lock_name.strip():
                raise ValueError("lock name under locks: must not be empty")
        return self


def load_workflow(path: Path) -> WorkflowSpec:
    """Read `path`, merged with the bases its `extends` names (`workflow_files.read_document`);
    the spec keeps the text a run journals (`WorkflowSpec.source`)."""
    return workflow_of(read_document(path))


def workflow_of(document: WorkflowDocument, *, context: dict[str, Any] | None = None) -> WorkflowSpec:
    """The validated spec of a read workflow.

    Raises:
        ValidationError: a workflow without `extends` is invalid.
        WorkflowFileError: a merged workflow is invalid; the message names the files.
    """
    try:
        spec = WorkflowSpec.model_validate(document.data, context=context)
    except ValidationError as exc:
        if not document.layers:
            raise
        raise WorkflowFileError(explain(exc, document.layers)) from exc
    spec._source = document.source
    spec._extends = document.bases
    spec._layers = document.layers
    return spec


def journaled_workflow_spec(
    source: bytes, extends: Sequence[str], *, context: dict[str, Any] | None = None
) -> WorkflowSpec:
    """The spec of the workflow a run journaled: `source` is merged and expanded already, so it is
    read as it is, and `extends` names the bases whose directories its prompts are looked up in."""
    spec = WorkflowSpec.model_validate(yaml.safe_load(source.decode("utf-8")), context=context)
    spec._source = source
    spec._extends = tuple(Path(base) for base in extends)
    return spec


def load_policy(path: Path, *, unchecked_plugins: bool = False) -> PolicySpec:
    """Parse `path`; the spec keeps the bytes it was parsed from (`PolicySpec.source`). With
    `unchecked_plugins`, notifiers and a sandbox provider not installed here, and settings files
    that do not exist, do not fail it: a reader of the policy that runs nothing needs none of them."""
    raw = path.read_bytes()
    data = yaml.safe_load(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path}: expected a YAML mapping")
    spec = PolicySpec.model_validate(data, context={UNCHECKED_PLUGINS: unchecked_plugins})
    spec._source = raw
    for name, account in spec.accounts.items():
        resolved = [str((path.parent / p).resolve()) for p in account.settings]
        for file in resolved:
            if not Path(file).is_file() and not unchecked_plugins:
                raise ValueError(f"{path}: account '{name}' names the settings file {file}, which does not exist")
        account.settings = resolved
    return spec
