"""Checks of a loaded workflow that read its prompt files (ADR-0001 P2: deterministic checks belong
to dopflow): every `on_findings` loop reaches the prompt it loops back to, a wave's prompts read
only what their side of the wave has, something reads every declared output, every name a condition
or template reads exists, and a condition reads only outputs an earlier step can produce."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple

from dopflow.conditions import condition_names
from dopflow.harnesses import adapter_for, available_harnesses
from dopflow.outputs import DEPRECATED_OUTPUTS, output_aliases
from dopflow.paths import runtime_suffixes
from dopflow.plugins import missing_provider_message
from dopflow.prompt_files import prompt_files, read_prompt_text
from dopflow.schema import (
    ALL_ROUTES,
    ENGINE_DEFINED_OUTPUTS,
    EXPERIMENT_PREFIX,
    RESERVED_PREFIXES,
    EdgeSpec,
    ModelEntry,
    ModuleSpec,
    NoRoute,
    PathsSpec,
    PolicySpec,
    RouteOverride,
    StepOrder,
    StepSpec,
    WorkflowSpec,
    enum_outputs,
    expression_names,
    reads_output,
)
from dopflow.workflow_files import place_of

_MUSTACHE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")

_WORKTREE_BOUND: frozenset[str] = frozenset({"read-only", "worktree-write"})
"""Access levels whose `exec` commands stay inside their worktree."""

_COMMENT_LINE = re.compile(r"^\s*#.*$", re.MULTILINE)
_PARENT_PATH = re.compile(
    r"(?<![\w.}])\.\./"  # `../x`; `a..b` and `./...` are no path segments
    r"|/\.\.(?![\w.])"  # `x/..`
    # `..` as a word of its own: `cd ..`, `ls ..`, `cd ".."`; a quote touching a word character
    # (`"$A".."$B"`, `"$A"..`, `.."$B"`) is part of a git revision range, not a word boundary
    r"""|(?<![^\s"'`=;|&(<>])(?<![^\s"'`=;|&()<>/]["'])\.\.(?![^\s"'`;|&)<>])(?!["'](?!\$\()[^\s"'`;|&)<>/])"""
)
def _runtime_path(spec: PathsSpec) -> re.Pattern[str] | None:
    """A pattern for the runtime directories `spec` sets inside the repository, each with the part of
    its word before it, which tells a relative path from an absolute one; None when none lies inside."""
    suffixes = sorted(runtime_suffixes(spec), key=len, reverse=True)
    if not suffixes:
        return None
    names = "|".join(re.escape(suffix) for suffix in suffixes)
    return re.compile(rf"""([^\s"'=:;|&()<>]*)((?:{names}))(?![\w-])""")


_ABSOLUTE_STARTS = ("/", "~", "$", "{")

ENGINE_READS: frozenset[str] = frozenset({"review.criteria", "unit.packages"})
"""Outputs the engine itself reads: `review.criteria` (it checks off the criteria the review reports met)
and `unit.packages` (it runs a unit's packages as the split delivered them)."""


CONTEXT_ROOTS: frozenset[str] = frozenset(
    {
        "task", "unit", "leaf", "run", "runs", "base", "lane", "attempt", "diff", "failure",
        "history", "snapshots", "milestone", "wave", "package",
    }
)
"""Top-level names of the engine's context in every prompt, `exec` cmd, `when:` and edge condition;
`tasks.comments` templates add `output`, `tasks.transitions` comments add `transition`."""


@dataclass(frozen=True)
class Issue:
    """One finding of `dop validate`: its severity, its message as the command prints it, and where
    it is: the flow with the step, or the module; all None for the workflow or policy as a whole."""

    severity: Literal["error", "warning"]
    message: str
    flow: str | None = None
    step: str | None = None
    module: str | None = None


@dataclass
class ValidationReport:
    """What `dop validate` prints: `errors` and `warnings` as messages, and each of them as an
    `Issue` with its place in `issues`, in the order the checks found them."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    def error(self, message: str, *, flow: str | None = None, step: str | None = None, module: str | None = None) -> None:
        """Record an error at its place."""
        self.errors.append(message)
        self.issues.append(Issue("error", message, flow, step, module))

    def warning(
        self, message: str, *, flow: str | None = None, step: str | None = None, module: str | None = None
    ) -> None:
        """Record a warning at its place."""
        self.warnings.append(message)
        self.issues.append(Issue("warning", message, flow, step, module))


def _name_files(wf: WorkflowSpec, report: ValidationReport, *, placed_only: bool = False) -> ValidationReport:
    """For a workflow with `extends`, `report` with the files that state the key each error is about;
    with `placed_only`, only an error at a module or flow of the workflow names them."""
    if not wf.extends_files:
        return report
    named = ValidationReport()
    for issue in report.issues:
        if issue.module:
            loc: tuple[str, ...] = ("modules", issue.module)
        elif issue.flow:
            loc = ("flows", issue.flow)
        else:
            loc = place_of(issue.message)
        message = issue.message
        if issue.severity == "error" and (loc or not placed_only):
            message = wf.name_files(loc, message)
        add = named.error if issue.severity == "error" else named.warning
        add(message, flow=issue.flow, step=issue.step, module=issue.module)
    return named


def arm_flows(policy: PolicySpec) -> set[str]:
    """The flows the arms of `policy`'s enabled experiments name."""
    return {arm.flow for exp in policy.experiments.values() if exp.enabled for arm in exp.arms.values() if arm.flow}


def _check_unreached_flows(wf: WorkflowSpec, arms: Collection[str], report: ValidationReport) -> None:
    reached = set(wf.reached_flows()).union(*(wf.flows_of(flow) for flow in arms))
    for flow in wf.flows:
        if flow not in reached:
            report.warning(
                f"flow '{flow}' is never run: no step of the entry flow or of scheduler.land leads to it, "
                f"and no experiment arm of a policy given with --policy names it",
                flow=flow,
            )


RESUME_KEY = ":resume"
"""Suffix of a module name under which the prompt-text maps (`all_prompt_texts`) hold its `resume_prompt` text."""


def all_prompt_texts(wf: WorkflowSpec, workflow_dir: Path) -> dict[str, str | None]:
    """The prompt text of every module by name, and of each `resume_prompt` under `<name>:resume`."""
    dirs = wf.prompt_dirs(workflow_dir)
    texts = {name: prompt_text(mod, dirs) for name, mod in wf.modules.items()}
    for name, mod in wf.modules.items():
        if mod.resume_prompt:
            texts[f"{name}{RESUME_KEY}"] = resume_prompt_text(mod, dirs)
    return texts


def resume_prompt_text(mod: ModuleSpec, prompt_dirs: Sequence[Path]) -> str | None:
    """`prompt_text` of `mod`'s `resume_prompt`; None for a module without one."""
    if not mod.resume_prompt:
        return None
    return prompt_text(mod.model_copy(update={"prompt": mod.resume_prompt}), prompt_dirs)


def prompt_text(mod: ModuleSpec, prompt_dirs: Sequence[Path]) -> str | None:
    """The prompt text the engine renders for `mod`: the file its `prompt` names, relative to the
    first of `prompt_dirs` (`WorkflowSpec.prompt_dirs`) that holds it, else the `prompt` value
    itself. None for a module without a prompt."""
    if not mod.prompt:
        return None
    file = next(prompt_files(mod.prompt, prompt_dirs, template=mod.prompt), None)
    return mod.prompt if file is None else read_prompt_text(file)


def _reads(names: set[str], key: str) -> bool:
    """Whether a set of referenced names reads output `key`, as `<key>` or `history.<key>`, under
    its own name or the name a deprecated output stands for."""
    return any(reads_output(names, alias) for alias in output_aliases(key))


def _template_names(text: str) -> set[str]:
    return set(_MUSTACHE.findall(text))


def _findings_key(mod: ModuleSpec) -> str | None:
    return next((k for k in mod.outputs if k.endswith(".findings")), None)


def _conditions(step: StepSpec) -> list[tuple[str, str | None, EdgeSpec | None]]:
    """The `when:` and edge conditions of `step` as `(what, expression, edge)`; pool `items:` is no condition."""
    out: list[tuple[str, str | None, EdgeSpec | None]] = [("when", step.when, None)]
    for edge_name, edge in (("on_fail", step.on_fail), ("on_findings", step.on_findings)):
        if edge is not None:
            out.append((f"{edge_name}.when", edge.when, edge))
    return out


def _names_output(name: str, declared: set[str]) -> bool:
    """Whether `name` is a declared output (any name the context reads it by), a value below one,
    or a section holding one."""
    return any(name == k or name.startswith(k + ".") or k.startswith(name + ".") for k in declared)


def _known(name: str, declared: set[str], roots: frozenset[str] = CONTEXT_ROOTS) -> bool:
    """Whether the context offers `name`: under one of its `roots`, as a declared output, or as
    `history.<key>` (and, where `output` is a root, `output.<key>`) of a declared output or an
    engine-owned output (`failure.*`, `diff.*`, `task.park`)."""
    root, _, rest = name.partition(".")
    if (root == "history" or root == "output" and root in roots) and rest:
        return _names_output(rest, declared) or rest.split(".", 1)[0] in RESERVED_PREFIXES
    return root in roots or _names_output(name, declared)


def _declared_names(wf: WorkflowSpec) -> set[str]:
    """Every output name the context reads: the modules' declared outputs, the control steps' `into:`
    and each pool's `<pool id>.landed` and `<pool id>.not_landed`."""
    names = {alias for mod in wf.modules.values() for key in mod.outputs for alias in output_aliases(key)}
    pools = {
        f"{step.step_id}.{key}"
        for steps in wf.flows.values()
        for step in steps
        if step.type == "pool"
        for key in ("landed", "not_landed")
    }
    return names | set(wf.step_outputs()) | pools


class _Template(NamedTuple):
    """A template the engine renders: where `dop validate` names it, its text, the context roots it
    may read, what it is (`prompt`, `resume_prompt`, `cmd`, `comment`, `labels`, `transition`) and
    the module or the flow and step it belongs to."""

    where: str
    text: str
    roots: frozenset[str]
    kind: str
    flow: str | None = None
    step: str | None = None
    module: str | None = None


def _templates(wf: WorkflowSpec, prompts: dict[str, str | None]) -> list[_Template]:
    """Every template the engine renders."""
    out: list[_Template] = []
    for name, mod in wf.modules.items():
        if prompts[name]:
            out.append(_Template(f"module '{name}': its prompt", prompts[name] or "", CONTEXT_ROOTS, "prompt", module=name))
        if prompts.get(f"{name}{RESUME_KEY}"):
            text = prompts[f"{name}{RESUME_KEY}"] or ""
            out.append(_Template(f"module '{name}': its resume_prompt", text, CONTEXT_ROOTS, "resume_prompt", module=name))
        if mod.type == "exec" and mod.cmd:
            out.append(_Template(f"module '{name}': its cmd", mod.cmd, CONTEXT_ROOTS, "cmd", module=name))
    for entry in wf.tasks.comments:
        where = f"tasks.comments node '{entry.node}': its template"
        out.append(_Template(where, entry.template, CONTEXT_ROOTS | {"output"}, "comment"))
    for flow_name, steps in wf.flows.items():
        for step in steps:
            for label in step.labels or []:
                where = f"flow '{flow_name}' step '{step.step_id}': its labels"
                out.append(_Template(where, label, CONTEXT_ROOTS, "labels", flow=flow_name, step=step.step_id))
    for event in type(wf.tasks.transitions).model_fields:
        transition = getattr(wf.tasks.transitions, event)
        if transition is not None and transition.comment:
            where = f"tasks.transitions.{event}: its comment"
            out.append(_Template(where, transition.comment, CONTEXT_ROOTS | {"transition"}, "transition"))
    return out


def _check_unknown_names(wf: WorkflowSpec, prompts: dict[str, str | None], report: ValidationReport) -> None:
    """Errors: a `when:` or edge condition reads a name the context does not offer. Warnings: a
    template does, since prose may quote template syntax. Pool `items:` stays unchecked: a pool reads
    items the engine looks up at run time (`wave.units`)."""
    declared = _declared_names(wf)
    for flow_name, steps in wf.flows.items():
        for step in steps:
            for what, expr, _ in _conditions(step):
                for name in sorted(condition_names(expr)):
                    if not _known(name, declared):
                        report.error(
                            f"flow '{flow_name}' step '{step.step_id}': {what} reads unknown name '{name}', "
                            f"which is neither a context name ({', '.join(sorted(CONTEXT_ROOTS))}) nor a declared output",
                            flow=flow_name,
                            step=step.step_id,
                        )
    for template in _templates(wf, prompts):
        for name in sorted(_template_names(template.text)):
            if not _known(name, declared, template.roots):
                report.warning(
                    f"{template.where} reads unknown placeholder '{{{{{name}}}}}', which is neither a context name "
                    f"nor a declared output",
                    flow=template.flow,
                    step=template.step,
                    module=template.module,
                )


def _check_output_order(wf: WorkflowSpec, report: ValidationReport) -> None:
    """Warnings: a `when:` or edge condition reads a declared output directly that no module which
    may run before it declares. `history.<key>` reads every attempt so far and stays unchecked, as do
    the engine-defined outputs and flows nothing runs."""
    producers: dict[str, set[str]] = {}
    for name, mod in wf.modules.items():
        for key in mod.outputs:
            if key not in ENGINE_DEFINED_OUTPUTS:
                producers.setdefault(key, set()).add(name)
    order = StepOrder(wf)
    for flow_name, steps in wf.flows.items():
        start = order.before[flow_name]
        if start is None:
            continue
        for i, step in enumerate(steps):
            prior = start | order.in_flow(flow_name, i)
            for what, expr, edge in _conditions(step):
                names = condition_names(expr)
                seen = prior | order.step_modules(step, edges=False) if edge is not None else prior
                for key, mods in sorted(producers.items()):
                    if mods & seen or not any(
                        n == alias or n.startswith(alias + ".") for n in names for alias in output_aliases(key)
                    ):
                        continue
                    report.warning(
                        f"flow '{flow_name}' step '{step.step_id}': {what} reads output '{key}', but no "
                        f"step or looping edge before it runs a module that declares it "
                        f"({', '.join(sorted(mods))})",
                        flow=flow_name,
                        step=step.step_id,
                    )


def _check_worktree_escapes(wf: WorkflowSpec, paths: PathsSpec, report: ValidationReport) -> None:
    """Errors: the `cmd` of an `exec` module that is bound to its worktree traverses to a parent
    directory or names a runtime directory (`paths.runs`, `paths.worktrees`: `.dopflow/runs` and
    `.dopflow/worktrees` unless the policy sets others inside the repository) by a relative path.
    Reads the `cmd` as written, without full-line shell comments."""
    runtime_path = _runtime_path(paths)
    for name, mod in wf.modules.items():
        if mod.type != "exec" or not mod.cmd or mod.access not in _WORKTREE_BOUND:
            continue
        cmd = _MUSTACHE.sub("{}", _COMMENT_LINE.sub("", mod.cmd))
        found: list[str] = []
        if parent := _PARENT_PATH.search(cmd):
            found.append(f"traverses to a parent directory ('{parent.group().strip()}')")
        runtime = (
            next((m for m in runtime_path.finditer(cmd) if not m[1].startswith(_ABSOLUTE_STARTS)), None)
            if runtime_path
            else None
        )
        if runtime:
            found.append(f"reads the runtime directory '{runtime[2]}' by a relative path")
        for what in found:
            report.error(
                f"module '{name}': its cmd {what}, but its access '{mod.access}' keeps it inside its worktree",
                module=name,
            )


def validate_workflow(
    wf: WorkflowSpec, workflow_dir: Path, paths: PathsSpec | None = None, *, arm_flows: Collection[str] = ()
) -> ValidationReport:
    """Errors: a `read-only` or `worktree-write` `exec` cmd leaves its worktree; an `on_findings` edge goes back to an agent module whose prompt does not reference the
    looping module's findings output; a `when:` or edge condition reads an unknown name; in a wave
    workflow, a wave step's prompt file reads the task, or a pool flow's prompt file reads an output
    of a wave step after the pool (`WorkflowSpec.wave_read_problems`). Warnings: a declared output
    nothing reads; a template reads an unknown placeholder; a condition reads an output only a later
    step produces; neither the entry flow, `scheduler.land` nor an experiment arm (`arm_flows`)
    reaches a flow."""
    report = ValidationReport()
    prompts = all_prompt_texts(wf, workflow_dir)
    _check_unknown_names(wf, prompts, report)
    _check_output_order(wf, report)
    _check_worktree_escapes(wf, paths or PathsSpec(), report)
    _check_unreached_flows(wf, arm_flows, report)

    for flow_name, steps in wf.flows.items():
        step_modules = {s.step_id: s.use for s in steps if s.use}
        for step in steps:
            edge = step.on_findings
            if edge is None or not step.use:
                continue
            key = _findings_key(wf.modules[step.use])
            if key is None:
                continue
            target = step_modules.get(edge.goto) if edge.goto else edge.call
            target_mod = wf.modules.get(target) if target else None
            if target is None or target_mod is None or target_mod.type != "agent":
                continue
            text = prompts[target]
            if text is None or _reads(_template_names(text), key):
                continue
            missing = (
                f"; its prompt file '{target_mod.prompt}' does not exist next to the workflow"
                if not any(
                    prompt_files(target_mod.prompt or "", wf.prompt_dirs(workflow_dir), template=target_mod.prompt or "")
                )
                else ""
            )
            hint = f"{{{{{key}}}}} or {{{{history.{key}}}}}"
            report.error(
                f"flow '{flow_name}' step '{step.step_id}': on_findings loops back to module "
                f"'{target}', whose prompt does not reference '{key}' "
                f"(add {hint}){missing}",
                flow=flow_name,
                step=step.step_id,
            )

    for problem in [*wf.wave_read_issues(prompts), *wf.parallel_read_issues(prompts)]:
        if problem.message not in report.errors:
            report.error(problem.message, flow=problem.flow, step=problem.step, module=problem.module)

    readers = output_readers(wf, prompts)
    for name, mod in wf.modules.items():
        for key in mod.outputs:
            if key in DEPRECATED_OUTPUTS:
                report.warning(
                    f"module '{name}' declares output '{key}', which is deprecated; declare "
                    f"'{DEPRECATED_OUTPUTS[key]}' instead",
                    module=name,
                )
            if unread_exemption(mod, key) is not None or readers[key]:
                continue
            report.warning(
                f"module '{name}' declares output '{key}', but no prompt, exec cmd, board comment, "
                f"when or edge condition reads it",
                module=name,
            )
    _check_descriptions(wf, report)
    _check_switch_defaults(wf, report)
    return _name_files(wf, report)


def _check_switch_defaults(wf: WorkflowSpec, report: ValidationReport) -> None:
    """Warnings: a `switch` step's `default` that no enum value can reach because `cases` already
    covers every value of `by`."""
    enums = enum_outputs(wf.modules)
    for flow_name, steps in wf.flows.items():
        for step in steps:
            if step.type == "switch" and step.by and step.default is not None:
                values = enums.get(step.by, [])
                if values and set(values) <= set(step.cases or {}):
                    report.warning(
                        f"flow '{flow_name}' step '{step.step_id}': switch default '{step.default}' is "
                        f"never reached because cases cover every value of '{step.by}'",
                        flow=flow_name,
                        step=step.step_id,
                    )


@dataclass(frozen=True)
class OutputReader:
    """A place that reads a declared output, as `dop validate` counts the reads of an output.

    `kind` is what reads it: a module's `prompt`, `resume_prompt` or `cmd`, a step's `when`,
    `items`, `from`, `on_fail.when`, `on_findings.when` or `labels`, or a board `comment` or
    `transition` comment template. `where` names the place as `dop validate` does; `module`, or
    `flow` with `step`, locates it."""

    kind: str
    where: str
    flow: str | None = None
    step: str | None = None
    module: str | None = None


def _name_readers(wf: WorkflowSpec, prompts: dict[str, str | None]) -> list[tuple[OutputReader, set[str]]]:
    """Every place that reads names, with the names it reads: the prompts, `resume_prompt`s and
    `exec` commands, the board comment and label templates, and the steps' `when:`, `items:`,
    `from:` and edge conditions."""
    readers: list[tuple[OutputReader, set[str]]] = []
    for name, mod in wf.modules.items():
        if prompts[name] is not None:
            reader = OutputReader("prompt", f"module '{name}': its prompt", module=name)
            readers.append((reader, _template_names(prompts[name] or "")))
        if resume := prompts.get(f"{name}{RESUME_KEY}"):
            reader = OutputReader("resume_prompt", f"module '{name}': its resume_prompt", module=name)
            readers.append((reader, _template_names(resume)))
        if mod.type == "exec" and mod.cmd:
            readers.append((OutputReader("cmd", f"module '{name}': its cmd", module=name), _template_names(mod.cmd)))
    for template in _templates(wf, prompts):
        if template.kind in {"comment", "labels", "transition"}:
            found = _template_names(template.text)
            reader = OutputReader(template.kind, template.where, template.flow, template.step)
            readers.append((reader, found | {n.removeprefix("output.") for n in found if n.startswith("output.")}))
    for flow_name, steps in wf.flows.items():
        for step in steps:
            exprs = [("when", step.when), ("items", step.items)]
            exprs += [(f"{edge_name}.when", edge.when) for edge_name, edge in _edges(step) if edge is not None]
            for kind, expr in exprs:
                if expr:
                    where = f"flow '{flow_name}' step '{step.step_id}': its {kind}"
                    readers.append((OutputReader(kind, where, flow_name, step.step_id), expression_names(expr)))
            if step.from_:
                where = f"flow '{flow_name}' step '{step.step_id}': its from"
                readers.append((OutputReader("from", where, flow_name, step.step_id), {step.from_}))
            if step.by:
                where = f"flow '{flow_name}' step '{step.step_id}': its by"
                readers.append((OutputReader("by", where, flow_name, step.step_id), {step.by}))
    return readers


def _edges(step: StepSpec) -> list[tuple[str, EdgeSpec | None]]:
    return [("on_fail", step.on_fail), ("on_findings", step.on_findings)]


def output_readers(
    wf: WorkflowSpec, prompts: dict[str, str | None], keys: list[str] | None = None
) -> dict[str, list[OutputReader]]:
    """The places that read each output, by key: every output a module declares, or `keys`. An
    output read under a deprecated name counts as read. Each module's prompt text is in `prompts`
    (`all_prompt_texts`)."""
    sources = _name_readers(wf, prompts)
    wanted = keys if keys is not None else [key for mod in wf.modules.values() for key in mod.outputs]
    return {key: [reader for reader, names in sources if _reads(names, key)] for key in wanted}


def unread_exemption(mod: ModuleSpec, key: str) -> str | None:
    """Why output `key` of `mod` needs no reader in the workflow, or None when it does: the engine
    reads it, it is optional, or `dop report` lists it (a recorded output, an experiment's arm)."""
    if key in ENGINE_READS:
        return "the engine reads it"
    if key in mod.optional_outputs:
        return "optional"
    if key in mod.recorded_outputs:
        return "dop report lists it"
    if key.startswith(EXPERIMENT_PREFIX):
        return "dop report lists the arm it picks"
    return None


def _check_descriptions(wf: WorkflowSpec, report: ValidationReport) -> None:
    """Warnings: a `description:` holds a `{{placeholder}}`; a description reaches no prompt, so the
    placeholder is never rendered."""
    places: list[tuple[str | None, str, dict[str, str]]] = [(wf.description, "the workflow's description", {})]
    places += [(text, f"flow '{flow}': its description", {"flow": flow}) for flow, text in wf.flow_descriptions.items()]
    places += [(mod.description, f"module '{name}': its description", {"module": name}) for name, mod in wf.modules.items()]
    places += [
        (step.description, f"flow '{flow}' step '{step.step_id}': its description", {"flow": flow, "step": step.step_id})
        for flow, steps in wf.flows.items()
        for step in steps
    ]
    for text, where, place in places:
        found = _MUSTACHE.search(text or "")
        if found:
            report.warning(
                f"{where} holds the placeholder '{found.group()}', but a description reaches no prompt "
                f"and is never rendered",
                **place,
            )


_ANY_TIER = "\0any-tier"
"""Stands for the tier a task brings when a node requests `{{task.tier}}`."""


def _requests(
    wf: WorkflowSpec, policy: PolicySpec
) -> tuple[dict[tuple[str, str | None], list[str]], dict[str, list[str]]]:
    """The `(kind, tier)` requests the workflow's agent modules can make, with the modules making
    each, and per kind the modules that request no tier only when a task has none. A node that
    requests the task's tier can request every tier the policy knows."""
    found: dict[tuple[str, str | None], list[str]] = {}
    from_task: dict[str, list[str]] = {}
    for name, mod in wf.modules.items():
        if mod.type != "agent":
            continue
        kind, tiers, untiered = module_request(mod, policy)
        if untiered:
            from_task.setdefault(kind, []).append(name)
        for each in tiers:
            found.setdefault((kind, each), []).append(name)
    return found, from_task


def module_request(mod: ModuleSpec, policy: PolicySpec) -> tuple[str, list[str | None], bool]:
    """The kind an agent module's `requires:` requests, the tiers it can request, and whether it
    also runs for a task without tier. A module that requests the task's tier (`{{task.tier}}`) can
    request every tier the policy knows; a task without tier is routed only by a `<kind>` route, so
    that request exists only where the policy declares one."""
    # imported here: the engine imports this module, so importing the engine at the top would make
    # `dopflow.validation` unimportable before `dopflow.engine`
    from dopflow.engine.context import parse_requires

    kind, tier = parse_requires(mod.requires, {"task": {"tier": _ANY_TIER}}, default_tier=_ANY_TIER)
    if tier != _ANY_TIER:
        return kind, [tier], False
    return kind, [*sorted(policy.tiers())], kind in policy.routes


def unused_route_keys(wf: WorkflowSpec, policy: PolicySpec, override: RouteOverride) -> list[str]:
    """The keys of the override's routes, in the order given, that no node of the workflow asks for:
    neither `*` nor the `<kind>` or a `<kind>:<tier>` an agent node can request (`module_request`)."""
    from dopflow.engine.resume_config import workflow_nodes

    splits = {step.split for steps in wf.flows.values() for step in steps if step.split}
    modules = [*workflow_nodes(wf).values(), *(wf.modules[name] for name in splits if name in wf.modules)]
    asked = {ALL_ROUTES}
    for mod in modules:
        if mod is None or mod.type != "agent":
            continue
        kind, tiers, _ = module_request(mod, policy)
        asked.add(kind)
        asked.update(f"{kind}:{tier}" for tier in tiers if tier)
    return [key for key in override.routes if key not in asked]


def _unappliable_efforts(policy: PolicySpec) -> list[str]:
    """Model entries whose effort no session gets: the adapter says the model name fixes the effort
    (`fixes_effort`) and takes no effort apart from it (`split_effort`)."""
    errors: list[str] = []
    for account_name, account in policy.accounts.items():
        adapter = adapter_for(account.harness)
        fixes = getattr(adapter, "fixes_effort", None)
        if fixes is None or hasattr(adapter, "split_effort"):
            continue
        for kind, value in account.models.items():
            entries = value.items() if isinstance(value, dict) else [(None, value)]
            for tier, entry in entries:
                if isinstance(entry, ModelEntry) and entry.effort and fixes(entry.model):
                    where = f"models.{kind}.{tier}" if tier else f"models.{kind}"
                    errors.append(
                        f"account '{account_name}': {where} sets effort '{entry.effort}', but harness "
                        f"'{account.harness}' takes the effort of '{entry.model}' from its name; drop the effort"
                    )
    return errors


def validate_policy(wf: WorkflowSpec, policy: PolicySpec) -> ValidationReport:
    """Errors: a kind and tier an agent module can request that no route covers, and a route
    account that declares no model for it (`models[kind][tier]`, ADR-0001 P2). Warnings include an
    `opt_in` account that no route lists, and an account whose harness is not installed. A node that requests
    `{{task.tier}}` can request every tier the policy's route and model keys name. A model
    entry's effort that its harness cannot apply is an error. A policy
    experiment whose name a declared output `experiment.<name>` also takes is an error."""
    report = ValidationReport()
    for problem in _unappliable_efforts(policy):
        report.error(problem)
    missing: dict[str, dict[tuple[str, str | None], list[str]]] = {}
    requests, from_task = _requests(wf, policy)
    for (kind, tier), modules in sorted(requests.items(), key=lambda item: (item[0][0], item[0][1] or "")):
        label = f"kind '{kind}' tier '{tier}'" if tier else f"kind '{kind}' without tier"
        try:
            accounts = policy.route_accounts_for(kind, tier)
        except NoRoute as exc:
            report.error(f"{label}, requested by {', '.join(modules)}: {exc}")
            continue
        if kind not in policy.routes and f"{kind}:{tier}" not in policy.routes:
            # no route of its own: the request takes every account, which no route lists
            if not any(a.model_of(kind, tier) is not None for a in policy.accounts.values()):
                report.warning(
                    f"{label}, requested by {', '.join(modules)}: no route covers it, so every account "
                    f"is a candidate, and none declares a model for it; every session runs its "
                    f"harness's default model"
                )
            continue
        for account_name in accounts:
            account = policy.accounts.get(account_name)
            if account is not None and account.model_of(kind, tier) is None:
                missing.setdefault(account_name, {})[(kind, tier)] = modules
    for kind, modules in sorted(from_task.items()):
        if (kind, None) in requests:
            continue  # a node requesting no tier is checked above, and its gap is an error
        accounts = policy.route_accounts_for(kind, None)
        names = [n for n in accounts if n in policy.accounts and policy.accounts[n].model_of(kind, None) is None]
        if not names:
            continue
        report.warning(
            f"a task without tier is routed by the route of kind '{kind}' (requested by "
            f"{', '.join(modules)}), but its account{'s' if len(names) > 1 else ''} "
            f"{', '.join(repr(n) for n in names)} declare{'' if len(names) > 1 else 's'} no model for "
            f"it; such a task runs the harness's default model"
        )
    for account_name, gaps in missing.items():
        for (kind, tier), modules in gaps.items():
            where = f"models.{kind}.{tier}" if tier else f"models.{kind}"
            report.error(
                f"account '{account_name}' is in a route of kind '{kind}'"
                f"{f' tier {tier!r}' if tier else ''} but declares no model for it "
                f"(requested by {', '.join(modules)}); declare {where}"
            )
    for name in wf.experiment_outputs:
        if name in policy.experiments:
            report.error(
                f"experiment '{name}' is both a policy.yaml experiment and the workflow's output "
                f"'experiment.{name}': a task has one arm per experiment; rename one of them"
            )
    routed = {name for route in policy.routes.values() for name in route.all_accounts()}
    installed = available_harnesses()
    for account_name, account in policy.accounts.items():
        if account.harness not in installed:
            problem = missing_provider_message("harness", account.harness, installed)
            report.warning(f"account '{account_name}': {problem}")
        if account.opt_in and account_name not in routed:
            report.warning(
                f"account '{account_name}' is opt_in and no route lists it, so --allow-harness "
                f"{account.harness} adds it only to the kinds the policy does not route; "
                f"list it in a route to place it there"
            )
    return _name_files(wf, report, placed_only=True)
