"""Read access to run directories and workflows for companions that show them (`dopflow.plugin`).

A companion, such as a web view of a wave, reads what dopflow owns through these functions: the
runs of a wave, each run's attempts with their timing, cost, outputs and the edge they took, the
workflow a run journaled, an attempt's prompt as it was sent and its session log as the runner's
adapter reads it (ADR-0001 P1). `read_workflow` and `read_journaled_workflow` read a workflow for
review: its descriptions, modules and prompt templates, which steps read each output, what
`dop validate` finds and, with a policy, how each agent step is routed. They read files and write
nothing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError

from dopflow.harnesses import harness_log_reader
from dopflow.journal import (
    EdgeTakenEvent,
    EventJournal,
    JournalEvent,
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RouteFallbackEvent,
    RunStartedEvent,
    WhenEvaluatedEvent,
    attempt_ref,
    board_task,
    cost_parts,
    node_key,
    runner_label,
    waiting_reason,
)
from dopflow.live_usage import load_journaled_policy, read_live_session_stats, split_session_cost
from dopflow.ownership import run_owned
from dopflow.plugins import available_task_providers
from dopflow.prompt_files import prompt_files
from dopflow.protocols import LogStep, RouteRequest
from dopflow.report import build_report
from dopflow.rules import IntakeConfig, UnitConfig
from dopflow.schema import (
    EXPERIMENT_PREFIX,
    UNCHECKED_PLUGINS,
    EdgeSpec,
    ExperimentSpec,
    ModuleSpec,
    NoRoute,
    PolicySpec,
    StepSpec,
    TaskConfig,
    TaskTransitions,
    WorkflowSpec,
    journaled_workflow_spec,
    load_policy,
    workflow_of,
)
from dopflow.tail import may_be_file, session_log_path
from dopflow.wave_view import build_wave_view, running_or_latest_wave, unit_run_journals
from dopflow.workflow_files import (
    WorkflowDocument,
    WorkflowFileError,
    WorkflowLayer,
    current_source,
    read_document,
    stated_in,
)

AttemptStatus = Literal["running", "waiting", "completed", "failed"]


class EdgeTaken(BaseModel):
    """A bounded edge an attempt's end followed: `edge` (`on_fail` or `on_findings`), the step it
    went to (`target`), the step a `call` returns to (`then`), and the rounds taken so far (`count`)."""

    edge: Literal["on_fail", "on_findings"]
    target: str
    then: str | None = None
    count: int


class AttemptRead(BaseModel):
    """One attempt of a node in one run, as the run's journal tells it.

    `node_id` is `<flow>/<step>`; `ref` is the attempt reference `<run>/<task>/<step>#<attempt>`
    (ADR-0001 terms), and `runner` the runner beside it (`claude:sonnet`), None for a node no agent
    ran. Starts that continue an interrupted attempt fold into it: `started_at` is its first start,
    `ended_at` its end, None while it runs or waits. `last_event_at` is the time of the last event that
    belongs to it: its end, or for an attempt without one the latest start, wait or other event of it,
    which is where an attempt whose process is gone stopped. `cost_usd` is the measured cost, None when no
    runner reported one; `cost_usd_estimated` dopflow's estimate apart from it. `waiting` says what
    a waiting attempt waits for, `resets_at` the account's reset (epoch seconds) when one is known.
    `edge` is the edge taken after the attempt ended, if any. `has_prompt` and `has_log` say whether
    `read_attempt_prompt` and `read_attempt_log` find a file; also true for one below a folder that
    cannot be entered, which those two raise `OSError` for. `experiment` and `arm` name the
    policy experiment and the arm that routed the attempt, None when no experiment applied.
    """

    run_id: str
    task_id: str | None = None
    node_id: str
    flow: str
    step_id: str
    module: str | None = None
    node_type: str
    attempt: int
    ref: str
    status: AttemptStatus = "running"
    started_at: str
    ended_at: str | None = None
    last_event_at: str | None = None
    duration_ms: int = 0
    runner: str | None = None
    account: str | None = None
    effort: str | None = None
    access: str | None = None
    experiment: str | None = None
    arm: str | None = None
    tokens: int = 0
    cost_usd: float | None = None
    cost_usd_estimated: float | None = None
    outputs: dict[str, Any] = Field(default_factory=dict)
    absent: list[str] = Field(default_factory=list)
    error: str | None = None
    end_kind: str | None = None
    waiting: str | None = None
    resets_at: int | None = None
    cmd: str | None = None
    exit_code: int | None = None
    head: str | None = None
    head_after: str | None = None
    edge: EdgeTaken | None = None
    has_prompt: bool = False
    has_log: bool = False


class RunRead(BaseModel):
    """A run as its journal tells it: its status (as `dop status` reconstructs it), its tasks (the
    unit's tasks in pass order, or the one task; none for a wave run), the wave run that started it (`wave_run`, None
    for a wave run or a run outside a wave), totals and every attempt in start order. `last_event_at`
    is the time of the last event in its journal, whichever step it belongs to. `waiting` says what
    the run's latest waiting node waits for. `experiments` holds each task's arms,
    `{<task>: {<experiment>: <arm>}}`, as `dop report` lists them: the arm policy.yaml assigned and
    the latest value of each `experiment.<name>` output; the arms of a wave run's own steps stand under
    its run id. A unit run of several tasks that planned
    its passes lists its `packages` in pass order and the tasks its split `left_out` (each parked)."""

    run_id: str
    workflow: str
    entry: str
    status: str
    wave_run: str | None = None
    tasks: list[str] = Field(default_factory=list)
    landed_tasks: list[str] = Field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None
    last_event_at: str | None = None
    cost_usd: float | None = None
    cost_usd_estimated: float | None = None
    tokens: int = 0
    error: str | None = None
    waiting: str | None = None
    experiments: dict[str, dict[str, str]] = Field(default_factory=dict)
    attempts: list[AttemptRead] = Field(default_factory=list)
    packages: list[list[str]] | None = None
    left_out: list[str] = Field(default_factory=list)


class ArmRead(BaseModel):
    """An arm of a policy experiment: the account it runs on, its weight, and the model and flow
    it sets, None when it keeps the routed ones."""

    account: str
    weight: int
    model: str | None = None
    flow: str | None = None


class ExperimentRead(BaseModel):
    """A policy experiment as policy.yaml declares it: the route key it applies to, whether it is
    enabled, its hypothesis, the samples per arm `dop compare` waits for, and its arms by name."""

    name: str
    applies_to: str
    enabled: bool
    hypothesis: str | None = None
    min_samples_per_arm: int
    arms: dict[str, ArmRead]


class EdgeRead(BaseModel):
    """A step's bounded `on_fail` or `on_findings` edge as the workflow declares it."""

    goto: str | None = None
    call: str | None = None
    then: str | None = None
    session: str | None = None
    when: str | None = None
    max: int
    min_severity: str = "low"
    stop_on_stagnation: bool = False
    exhausted: str = "fail"
    fail_severity: str | None = None
    park: bool = False


class StepRead(BaseModel):
    """A step of a flow: its id, the module it uses and that module's type (`agent`, `exec`), or
    the step's own type (`pool`, `subflow`, `file-tasks`, `switch`) with the flow it runs (`run`),
    its `when:` condition, `lock`, and its edges. `description` is the step's own. A pool carries
    `items`, `concurrency`, `land_per`, `split`, `order` and `intake` as the workflow sets them; a
    `file-tasks` step the output it reads (`from_output`), the output it delivers (`into`) and its
    `labels`; a `switch` step the enum output it branches on (`by`), its `cases` mapping values to
    flows, and its optional `default` flow; a `parallel` step the `modules` it runs at the same time,
    how many of them must deliver (`min`) and the output that lists the failed ones (`into`)."""

    step_id: str
    type: str
    module: str | None = None
    access: str | None = None
    run: str | None = None
    when: str | None = None
    lock: str | None = None
    on_fail: EdgeRead | None = None
    on_findings: EdgeRead | None = None
    description: str | None = None
    items: str | None = None
    concurrency: int | None = None
    land_per: str | None = None
    split: str | None = None
    order: str | None = None
    intake: str | None = None
    from_output: str | None = None
    into: str | None = None
    labels: list[str] = Field(default_factory=list)
    by: str | None = None
    cases: dict[str, str] = Field(default_factory=dict)
    default: str | None = None
    modules: list[str] = Field(default_factory=list)
    min: int | None = None


class WorkflowRead(BaseModel):
    """The workflow a run journaled: its name, entry flow, the flow `scheduler.land` names (`land`,
    None without one), and every flow's steps in order. `description` is the workflow's, and
    `flow_descriptions` each described flow's, by flow."""

    name: str
    entry: str
    land: str | None = None
    flows: dict[str, list[StepRead]] = Field(default_factory=dict)
    description: str | None = None
    flow_descriptions: dict[str, str] = Field(default_factory=dict)


class UnitRead(BaseModel):
    """A unit of a wave's pool: its id, its tasks, its position in start order, the unit run its
    pool started last (None before it starts), that run's lane, and its status (`waiting`,
    `running`, `interrupted`, or how its unit run ended: `ok`, `failed`, `parked`, `closed`,
    `not_started`). `packages` are the packages its unit run split the tasks into, in pass order, once
    it planned them."""

    id: str
    pool: str
    tasks: list[str]
    order: int
    run_id: str | None = None
    lane: str | None = None
    status: str
    packages: list[list[str]] | None = None


class WaveRead(BaseModel):
    """A wave run, its units and the unit runs it started. `live` is True while a scheduler process
    runs the wave. `workflow` is the workflow the wave run journaled, None when its copy is gone or
    no longer parses."""

    wave: RunRead
    live: bool
    units: list[UnitRead] = Field(default_factory=list)
    runs: list[RunRead] = Field(default_factory=list)
    workflow: WorkflowRead | None = None


class AttemptLog(BaseModel):
    """An attempt's session log: `steps` as the harness's `LogReader` reads it, or None when the
    attempt ran no harness with a log reader; `lines` the raw lines then (an exec attempt's output)."""

    harness: str | None = None
    steps: list[LogStep] | None = None
    lines: list[str] | None = None


def _run_dir(runs_dir: Path, run_id: str) -> Path:
    """The directory of `run_id` under `runs_dir`; a run id is one plain directory name."""
    if not run_id or run_id in {".", ".."} or "/" in run_id or "\\" in run_id:
        raise LookupError(f"no run {run_id!r}")
    run_dir = runs_dir / run_id
    if not (run_dir / "events.jsonl").is_file():
        raise LookupError(f"no run {run_id!r} under {runs_dir}")
    return run_dir


def _edge(spec: EdgeSpec | None) -> EdgeRead | None:
    if spec is None:
        return None
    return EdgeRead(
        goto=spec.goto,
        call=spec.call,
        then=spec.then,
        session=spec.session,
        when=spec.when,
        max=spec.max,
        min_severity=spec.min_severity,
        stop_on_stagnation=spec.stop_on_stagnation,
        exhausted=spec.exhausted,
        fail_severity=spec.fail_severity,
        park=spec.park,
    )


def _step(raw: Any, modules: dict[str, ModuleSpec]) -> StepRead | None:
    try:
        step = StepSpec.model_validate(raw)
    except ValueError:
        if not isinstance(raw, dict) or not {"on_fail", "on_findings"} & set(raw):
            return None
        try:  # a step whose edge does not parse still reads, without its edges
            step = StepSpec.model_validate({k: v for k, v in raw.items() if k not in {"on_fail", "on_findings"}})
        except ValueError:
            return None
    module = modules.get(step.use) if step.use else None
    return StepRead(
        step_id=step.step_id,
        type=module.type if module is not None else str(step.type or "step"),
        module=step.use,
        access=module.access if module is not None else None,
        run=step.run,
        when=step.when,
        lock=step.lock or (module.lock if module is not None else None),
        on_fail=_edge(step.on_fail),
        on_findings=_edge(step.on_findings),
        description=step.description,
        items=step.items,
        concurrency=step.concurrency,
        land_per=step.land_per,
        split=step.split,
        order=step.order,
        intake=step.intake,
        from_output=step.from_,
        into=step.into,
        labels=list(step.labels or []),
        by=step.by,
        cases=dict(step.cases or {}),
        default=step.default,
        modules=list(step.modules or []),
        min=step.min_delivered if step.type == "parallel" else None,
    )


def workflow_read(data: dict[str, Any]) -> WorkflowRead:
    """The `WorkflowRead` of a workflow file's mapping, read module by module and step by step, so
    a workflow whose task provider or runner is not installed here, or that an older dopflow wrote,
    still reads; a module or step that does not parse is left out."""
    modules: dict[str, ModuleSpec] = {}
    for name, raw in (data.get("modules") or {}).items():
        try:
            modules[str(name)] = ModuleSpec.model_validate(raw)
        except ValueError:
            continue
    flows: dict[str, list[StepRead]] = {}
    described: dict[str, str] = {}
    for flow, value in (data.get("flows") or {}).items():
        steps = value.get("steps") if isinstance(value, dict) else value  # a flow written as a mapping
        if isinstance(value, dict) and isinstance(value.get("description"), str):
            described[str(flow)] = value["description"]
        rows = [_step(raw, modules) for raw in steps or []] if isinstance(steps, list) else []
        flows[str(flow)] = [row for row in rows if row is not None]
    scheduler = data.get("scheduler") if isinstance(data.get("scheduler"), dict) else {}
    land = scheduler.get("land") if scheduler else None
    description = data.get("description")
    return WorkflowRead(
        name=str(data.get("name") or ""),
        entry=str(data.get("entry") or "build"),
        land=str(land) if land else None,
        flows=flows,
        description=description if isinstance(description, str) else None,
        flow_descriptions=described,
    )


def _journaled_workflow(run_dir: Path, events: list[JournalEvent]) -> WorkflowRead | None:
    started = [ev for ev in events if isinstance(ev, RunStartedEvent) and ev.workflow_file is not None]
    if not started:
        return None
    source = started[-1].workflow_file
    assert source is not None
    path = (run_dir / source.copy_path).resolve()
    if not path.is_relative_to(run_dir.resolve()) or not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return workflow_read(data) if isinstance(data, dict) else None


def _add(total: float | None, part: float | None) -> float | None:
    if part is None:
        return total
    return (total or 0.0) + part


def _mark_last_event(ev: JournalEvent, latest: dict[str, AttemptRead]) -> None:
    """Set `last_event_at` of the open attempt `ev` belongs to, if any. A `when:` decision and a route
    fallback come before a start, so they belong to no attempt that already runs."""
    node_id = getattr(ev, "node_id", None)
    if node_id is None or isinstance(ev, WhenEvaluatedEvent | RouteFallbackEvent):
        return
    rec = latest.get(node_key(node_id, getattr(ev, "task_id", None)))
    if rec is not None and rec.ended_at is None and getattr(ev, "attempt", rec.attempt) == rec.attempt:
        rec.last_event_at = ev.ts


def _attempts(
    run_id: str,
    run_dir: Path,
    events: list[JournalEvent],
    *,
    policy: PolicySpec | None = None,
    starts: list[list[NodeStartedEvent]] | None = None,
    parks: dict[int, str] | None = None,
) -> tuple[list[AttemptRead], int, float | None, float | None]:
    """The attempts `events` tell of; `starts`, when given, gets each attempt's `node_started`
    events at the attempt's index, and `parks` the park reason of each attempt the run parked on,
    by its index."""
    attempts: list[AttemptRead] = []
    starts_of: dict[int, list[NodeStartedEvent]] = {}  # id(attempt) -> its starts
    latest: dict[str, AttemptRead] = {}  # node key -> its latest attempt
    meta: dict[int, tuple[str | None, str | None, str | None]] = {}  # id(attempt) -> (harness, log_path, model)
    for ev in events:
        _mark_last_event(ev, latest)
        if isinstance(ev, NodeStartedEvent):
            key = node_key(ev.node_id, ev.task_id)
            current = latest.get(key)
            if current is not None and current.attempt == ev.attempt and current.ended_at is None:
                current.status = "running"  # a start that continues an interrupted attempt
                starts_of[id(current)].append(ev)
                current.waiting = current.resets_at = current.cmd = current.exit_code = None
                if ev.harness:
                    current.runner = runner_label(ev.harness, ev.model)
                if ev.account:
                    current.account = ev.account
                if ev.log_path:
                    cont_log = session_log_path(run_dir, ev.log_path)
                    current.has_log = cont_log is not None and may_be_file(cont_log)
                meta[id(current)] = (ev.harness, ev.log_path, ev.model)
                continue
            prompt = (run_dir / ev.prompt_path) if ev.prompt_path else None
            log = session_log_path(run_dir, ev.log_path) if ev.log_path else None
            current = AttemptRead(
                run_id=run_id,
                task_id=ev.task_id,
                node_id=ev.node_id,
                flow=ev.flow,
                step_id=ev.step_id,
                module=ev.module,
                node_type=ev.node_type,
                attempt=ev.attempt,
                ref=attempt_ref(run_id, ev.task_id, ev.step_id, ev.attempt),
                started_at=ev.ts,
                last_event_at=ev.ts,
                runner=runner_label(ev.harness, ev.model),
                account=ev.account,
                effort=ev.effort,
                access=ev.access,
                experiment=ev.experiment,
                arm=ev.arm,
                head=ev.head,
                has_prompt=prompt is not None and may_be_file(prompt),
                has_log=log is not None and may_be_file(log),
            )
            latest[key] = current
            meta[id(current)] = (ev.harness, ev.log_path, ev.model)
            attempts.append(current)
            starts_of[id(current)] = [ev]
            if starts is not None:
                starts.append(starts_of[id(current)])
        elif isinstance(ev, NodeWaitingEvent | NodeCompletedEvent | NodeFailedEvent | NodeCancelledEvent):
            rec = latest.get(node_key(ev.node_id, ev.task_id))
            if rec is None:
                continue
            measured, estimated = cost_parts(ev)
            rec.cost_usd = _add(rec.cost_usd, measured)
            rec.cost_usd_estimated = _add(rec.cost_usd_estimated, estimated)
            if isinstance(ev, NodeCancelledEvent):
                continue
            rec.tokens += ev.tokens
            rec.duration_ms += ev.duration_ms
            # a wait that parks the run on an ended attempt carries neither: the attempt keeps its own
            rec.cmd = rec.cmd if ev.cmd is None else ev.cmd
            rec.exit_code = rec.exit_code if ev.exit_code is None else ev.exit_code
            if isinstance(ev, NodeWaitingEvent):
                rec.status = "waiting"
                rec.waiting = ev.reason
                rec.resets_at = ev.resets_at
                if ev.parks_step and parks is not None:
                    parks[next(i for i, a in enumerate(attempts) if a is rec)] = ev.reason
                continue
            rec.status = "completed" if isinstance(ev, NodeCompletedEvent) else "failed"
            rec.ended_at = ev.ts
            rec.waiting = rec.resets_at = None
            rec.outputs = dict(ev.outputs)
            rec.absent = list(ev.absent or [])
            if isinstance(ev, NodeCompletedEvent):
                rec.head_after = ev.head
            else:
                rec.error = ev.error
                rec.end_kind = ev.end_kind
        elif isinstance(ev, EdgeTakenEvent):
            rec = latest.get(node_key(ev.node_id, ev.task_id))
            if rec is not None:
                rec.edge = EdgeTaken(edge=ev.edge, target=ev.target, then=ev.then, count=ev.count)
    live_tokens = 0
    live_cost_total: float | None = None
    live_est_total: float | None = None
    for rec in attempts:
        if rec.status != "running" or rec.ended_at is not None or not rec.has_log:
            continue
        harness, log_path, model = meta.get(id(rec), (None, None, None))
        stats = read_live_session_stats(run_dir, log_path, harness)
        if stats is None:
            continue
        if stats.tokens is not None and stats.tokens > 0:
            rec.tokens += stats.tokens
            live_tokens += stats.tokens
        account = policy.accounts.get(rec.account) if (policy is not None and rec.account) else None
        live_cost, live_est = split_session_cost(
            account=account,
            runner_cost_usd=stats.cost_usd,
            usage=stats.usage,
            models=(stats.model, model),
        )
        rec.cost_usd = _add(rec.cost_usd, live_cost)
        rec.cost_usd_estimated = _add(rec.cost_usd_estimated, live_est)
        live_cost_total = _add(live_cost_total, live_cost)
        live_est_total = _add(live_est_total, live_est)
    return attempts, live_tokens, live_cost_total, live_est_total


def _experiments(events: list[JournalEvent]) -> dict[str, dict[str, str]]:
    """Each task's arms: the arm policy.yaml assigned at a node's start, and the latest value of
    an `experiment.<name>` output, which a workflow sets to pick an arm itself."""
    arms: dict[str, dict[str, str]] = {}
    for ev in events:
        task = getattr(ev, "task_id", None)
        if task is None:
            continue
        if isinstance(ev, NodeStartedEvent) and ev.experiment and ev.arm:
            arms.setdefault(task, {})[ev.experiment] = ev.arm
        elif isinstance(ev, NodeCompletedEvent):
            for key, value in ev.outputs.items():
                if key.startswith(EXPERIMENT_PREFIX) and len(key) > len(EXPERIMENT_PREFIX) and value is not None:
                    arms.setdefault(task, {})[key.removeprefix(EXPERIMENT_PREFIX)] = str(value)
    return arms


def _run(
    journal: EventJournal,
    *,
    starts: list[list[NodeStartedEvent]] | None = None,
    parks: dict[int, str] | None = None,
) -> RunRead:
    events = journal.read_events()
    state = journal.reconstruct()
    policy = load_journaled_policy(journal.run_dir, events)
    tasks = list(state.unit_tasks or [])
    if not tasks:
        started = (board_task(ev.task_id, journal.run_id) for ev in events if isinstance(ev, NodeStartedEvent))
        tasks = list(dict.fromkeys(t for t in started if t))
    attempts, live_tokens, live_cost, live_est = _attempts(
        journal.run_id, journal.run_dir, events, policy=policy, starts=starts, parks=parks
    )
    cost_usd = _add(state.total_cost_usd if state.has_known_cost else None, live_cost)
    cost_usd_estimated = _add(state.total_cost_usd_estimated if state.has_estimated_cost else None, live_est)
    tokens = state.total_tokens + live_tokens
    return RunRead(
        run_id=state.run_id or journal.run_id,
        workflow=state.workflow,
        entry=state.entry,
        status=state.status,
        wave_run=state.wave_run,
        tasks=tasks,
        landed_tasks=list(state.landed_tasks),
        started_at=state.started_at,
        finished_at=state.finished_at,
        last_event_at=events[-1].ts if events else None,
        cost_usd=cost_usd,
        cost_usd_estimated=cost_usd_estimated,
        tokens=tokens,
        error=state.error,
        waiting=waiting_reason(state),
        experiments=_experiments(events),
        attempts=attempts,
        packages=state.packages,
        left_out=[e.task for e in state.left_out],
    )


def read_events(runs_dir: Path, run_id: str) -> list[BaseModel]:
    """The journal of run `run_id` under `runs_dir`, one event model per line, oldest first.

    `dopflow.plugin` exports the event classes a companion reads; it passes over the others.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    return list(EventJournal(_run_dir(runs_dir, run_id)).read_events())


def run_is_live(runs_dir: Path, run_id: str) -> bool:
    """Whether a process runs or closes run `run_id` under `runs_dir` now: a wave, a scheduler, or a
    `dop run` or `dop resume` of one task, which `dop status` does not report. A run without
    `run_completed` that is not live was interrupted."""
    return run_owned(runs_dir, run_id)


def read_report(runs_dir: Path, run_id: str) -> dict[str, Any]:
    """The data of `dop report --json` for run `run_id`, without the commit subjects git holds; a
    wave run lists its unit runs under `unit_runs`. Built from the journals alone.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    return build_report(EventJournal(_run_dir(runs_dir, run_id)))


def read_run(runs_dir: Path, run_id: str) -> RunRead:
    """The run `run_id` under `runs_dir`.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    return _run(EventJournal(_run_dir(runs_dir, run_id)))


def read_run_starts(
    runs_dir: Path, run_id: str
) -> tuple[RunRead, list[list[NodeStartedEvent]], dict[int, str]]:
    """`read_run`, with the `node_started` events of each attempt at the attempt's index, and the
    park reason of each attempt the run parked on (`on_fail.park`), by its index.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    starts: list[list[NodeStartedEvent]] = []
    parks: dict[int, str] = {}
    return _run(EventJournal(_run_dir(runs_dir, run_id)), starts=starts, parks=parks), starts, parks


def read_experiments(policy_path: Path | None) -> dict[str, ExperimentRead]:
    """The experiments the policy at `policy_path` declares, by name; empty without a policy.

    Only the `experiments` section is validated, so a key of the policy that needs an adapter not
    installed beside the caller (a notifier, a harness) does not keep the experiments from it.

    Raises:
        ValueError: the policy file is no YAML, or its `experiments` do not validate.
        TypeError: the policy file, or its `experiments`, is no mapping.
        OSError: the policy file cannot be read.
    """
    if policy_path is None:
        return {}
    try:
        data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{policy_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"{policy_path}: expected a YAML mapping")
    raw = data.get("experiments") or {}
    if not isinstance(raw, dict):
        raise TypeError(f"{policy_path}: experiments: expected a mapping")
    return {str(name): _experiment(str(name), ExperimentSpec.model_validate(entry)) for name, entry in raw.items()}


def _experiment(name: str, spec: ExperimentSpec) -> ExperimentRead:
    return ExperimentRead(
        name=name,
        applies_to=spec.applies_to,
        enabled=spec.enabled,
        hypothesis=spec.hypothesis,
        min_samples_per_arm=spec.min_samples_per_arm,
        arms={
            arm: ArmRead(account=a.account or a.pool or "", weight=a.weight, model=a.model, flow=a.flow)
            for arm, a in spec.arms.items()
        },
    )


def read_wave(runs_dir: Path, run_id: str | None = None) -> WaveRead | None:
    """The wave run `run_id`, or the wave `run_id` belongs to when it is a unit run; without
    `run_id` the wave a live scheduler runs, else the wave of the latest run. None when there is
    no such wave.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
    """
    live = False
    if run_id is None:
        journal, live = running_or_latest_wave(runs_dir)
        if journal is None:
            return None
    else:
        journal = EventJournal(_run_dir(runs_dir, run_id))
        state = journal.reconstruct()
        if state.wave_units is None:
            if not state.wave_run:
                return None
            journal = EventJournal(_run_dir(runs_dir, state.wave_run))
        running, running_live = running_or_latest_wave(runs_dir)
        live = running_live and running is not None and running.run_id == journal.run_id
    view = build_wave_view(runs_dir, journal, live=live)
    state = journal.reconstruct()
    unit_tasks = state.wave_unit_tasks or {}
    units = [
        UnitRead(
            id=u["id"],
            pool=pool["node_id"],
            tasks=list(unit_tasks.get(u["id"], [u["id"]])),
            order=u["order"],
            run_id=u["run_id"],
            lane=u["lane"],
            status=u["status"],
            packages=u.get("packages"),
        )
        for pool in view["pools"]
        for u in pool["units"]
    ]
    return WaveRead(
        wave=_run(journal),
        live=live,
        units=units,
        runs=[_run(unit) for unit in unit_run_journals(runs_dir, journal.run_id)],
        workflow=_journaled_workflow(journal.run_dir, journal.read_events()),
    )


def _started(run_dir: Path, node_id: str, attempt: int, task_id: str | None) -> list[NodeStartedEvent]:
    found = [
        ev
        for ev in EventJournal(run_dir).read_events()
        if isinstance(ev, NodeStartedEvent)
        and ev.node_id == node_id
        and ev.attempt == attempt
        and ev.task_id == task_id
    ]
    if not found:
        raise LookupError(f"no attempt {node_id}#{attempt}{f' of {task_id}' if task_id else ''} in run {run_dir.name}")
    return found


def read_attempt_prompt(
    runs_dir: Path, run_id: str, node_id: str, attempt: int, task_id: str | None = None
) -> str | None:
    """The prompt the attempt's latest start sent, as dopflow kept it; None for an attempt that
    sent none (an exec node) or whose prompt file is gone.

    Raises:
        LookupError: no such run or attempt.
    """
    run_dir = _run_dir(runs_dir, run_id)
    starts = [ev for ev in _started(run_dir, node_id, attempt, task_id) if ev.prompt_path]
    if not starts:
        return None
    return read_prompt_file(run_dir, starts[-1].prompt_path)


def read_prompt_file(run_dir: Path, prompt_path: str | None) -> str | None:
    """The prompt file `prompt_path` of the run in `run_dir`; None when it is gone, lies outside
    the run directory or none is named."""
    if not prompt_path:
        return None
    path = (run_dir / prompt_path).resolve()
    if not path.is_relative_to(run_dir.resolve()) or not may_be_file(path):
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def read_attempt_log(
    runs_dir: Path, run_id: str, node_id: str, attempt: int, task_id: str | None = None
) -> AttemptLog | None:
    """The attempt's session log as its harness's `LogReader` reads it, or its raw lines when the
    attempt ran no harness with a log reader; None when the attempt has no log. It reads the log of
    an attempt that still runs as far as it is written.

    Raises:
        LookupError: no such run or attempt.
    """
    run_dir = _run_dir(runs_dir, run_id)
    return read_log_of_starts(run_dir, _started(run_dir, node_id, attempt, task_id))


def read_log_of_starts(run_dir: Path, attempt_starts: list[NodeStartedEvent]) -> AttemptLog | None:
    """`read_attempt_log` for the attempt of the run in `run_dir` whose `node_started` events are
    `attempt_starts`, without reading the journal."""
    starts = [ev for ev in attempt_starts if ev.log_path]
    if not starts:
        return None
    path = session_log_path(run_dir, str(starts[-1].log_path))
    if not may_be_file(path):
        return None
    lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").split("\n") if ln.strip()]
    harness = starts[-1].harness
    read = harness_log_reader(harness) if harness else None
    if read is None:
        return AttemptLog(harness=harness, lines=lines)
    return AttemptLog(harness=harness, steps=read(lines))


class OutputDeclRead(BaseModel):
    """An output a module declares: its key, whether it is optional, the closed set of values it
    takes (`enum`, None without one) and whether `dop report` records it (`record`)."""

    key: str
    optional: bool = False
    enum: list[str] | None = None
    record: bool = False


class RetryOnExitRead(BaseModel):
    """An exec module's `retry_on_exit`: the exit `codes` that run the command again, up to `max`
    times, `wait_seconds` apart."""

    codes: list[int]
    max: int
    wait_seconds: float


class ModuleRead(BaseModel):
    """A module as the workflow declares it, with what its node is told.

    `prompt` is the `prompt:` value as written and `prompt_text` the template the engine renders:
    the file `prompt` names next to the workflow (`prompt_file` True), else `prompt` itself.
    `resume_prompt`, `resume_prompt_file` and `resume_prompt_text` are the same for the prompt a
    resumed session gets. `placeholders` lists the names its prompts and `cmd` read. `used_by` lists
    the steps that run it (`<flow>/<step>`), `called_by` the steps whose `on_fail` or `on_findings`
    edge calls it (`call`, `then`)."""

    name: str
    type: str
    description: str | None = None
    access: str
    requires: str | None = None
    cmd: str | None = None
    prompt: str | None = None
    prompt_file: bool = False
    prompt_text: str | None = None
    resume_prompt: str | None = None
    resume_prompt_file: bool = False
    resume_prompt_text: str | None = None
    prompt_source: str = "workflow"
    session: str = "fresh"
    lock: str | None = None
    interactive: bool = False
    park_on_exit: int | None = None
    retry_on_exit: RetryOnExitRead | None = None
    residual_findings: str = "note"
    outputs: list[OutputDeclRead] = Field(default_factory=list)
    placeholders: list[str] = Field(default_factory=list)
    used_by: list[str] = Field(default_factory=list)
    called_by: list[str] = Field(default_factory=list)


class OutputReaderRead(BaseModel):
    """A place that reads an output, as `dop validate` counts the reads: `kind` (`prompt`,
    `resume_prompt`, `cmd`, `when`, `items`, `from`, `on_fail.when`, `on_findings.when`, `labels`,
    `comment`, `transition`), `where` as `dop validate` names it, and the `module`, or the `flow`
    and `step`, it belongs to."""

    kind: str
    where: str
    flow: str | None = None
    step: str | None = None
    module: str | None = None


class OutputRead(BaseModel):
    """An output of the workflow: the modules that declare it, the control steps that deliver it
    (`<flow>/<step>`: a `file-tasks` step's `into`, a pool's `<pool>.landed` and `<pool>.not_landed`),
    and every place that reads it. `exempt` says why it needs no reader (`optional`, the engine or
    `dop report` reads it); `unread` is True for a declared output nothing reads, which
    `dop validate` warns about."""

    key: str
    modules: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    readers: list[OutputReaderRead] = Field(default_factory=list)
    exempt: str | None = None
    unread: bool = False


class IssueRead(BaseModel):
    """An error or warning `dop validate` reports, with the flow and step, or the module, it
    concerns; all None for the workflow or the policy as a whole."""

    severity: Literal["error", "warning"]
    message: str
    flow: str | None = None
    step: str | None = None
    module: str | None = None


class AccountRouteRead(BaseModel):
    """An account a route may take, in route order: its harness, the model and effort a session of
    the route's kind and tier runs on it, whether it is `opt_in`, and whether an automatic route
    takes it (`automatic`: False for an `opt_in` account a run does not allow)."""

    account: str
    harness: str
    model: str
    effort: str | None = None
    opt_in: bool = False
    automatic: bool = True


class AfterRouteRead(BaseModel):
    """One `after:` branch of a route, keyed by the preceding account."""

    prefer: str | None = None
    accounts: list[AccountRouteRead] = Field(default_factory=list)
    fallback: list[AccountRouteRead] = Field(default_factory=list)


class TierRouteRead(BaseModel):
    """The route of one tier an agent module can request (`tier` None: no tier): the route key that
    covers it (None: no route, every account is a candidate), its preference, its accounts, its
    `fallback` accounts, its `after` branches keyed by preceding account, the enabled experiments
    that apply to it, and `error` when the policy routes the kind but covers no such tier."""

    tier: str | None = None
    route: str | None = None
    prefer: str | None = None
    accounts: list[AccountRouteRead] = Field(default_factory=list)
    fallback: list[AccountRouteRead] = Field(default_factory=list)
    after: dict[str, AfterRouteRead] = Field(default_factory=dict)
    experiments: list[str] = Field(default_factory=list)
    error: str | None = None


class ModuleRouteRead(BaseModel):
    """How the policy routes an agent module, as `dop run` routes a fresh session of it before any
    quota is read: the kind its `requires:` requests and the route of each tier it can request.
    A module that requests the task's tier gets one route per tier the policy knows, and one
    without tier when a task without tier is routed too."""

    kind: str
    requires: str | None = None
    tiers: list[TierRouteRead] = Field(default_factory=list)


class TransitionRead(BaseModel):
    """What dopflow writes to the board on one run event: the canonical status `to`, the labels it
    adds and removes, and the comment template it posts, None for none."""

    event: str
    to: str
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    comment: str | None = None


class BoardRead(BaseModel):
    """What a workflow reads of the task board and writes to it.

    `provider` names the task provider, `installed` whether it is installed here, and `options` are
    its options as the workflow sets them. `intake_status`, `intake_labels` and
    `intake_exclude_labels` say which tasks a wave admits; `units_by` (`task`, `parent` or `label`)
    and `units_label_prefix` how the admitted tasks form units. `conflict_rule` and `blocked_label`
    are as set. `transitions` holds the board write of each run event that writes one, in event
    order, and `comment_steps` the steps whose attempts post a board comment."""

    provider: str
    installed: bool
    options: dict[str, Any] = Field(default_factory=dict)
    intake_status: list[str] = Field(default_factory=list)
    intake_labels: list[str] = Field(default_factory=list)
    intake_exclude_labels: list[str] = Field(default_factory=list)
    units_by: str = "task"
    units_label_prefix: str | None = None
    conflict_rule: str
    blocked_label: str | None = None
    transitions: list[TransitionRead] = Field(default_factory=list)
    comment_steps: list[str] = Field(default_factory=list)


class WorkflowFileRead(BaseModel):
    """A workflow read for review.

    `path` is the file read, `sha256` the digest of the workflow read from it, `workflow_dir` the
    directory its prompt files are read from, before those of the files it `extends`. A workflow
    with `extends` or variables is read merged and expanded. For a journaled copy, `run_id` is the run that journaled it, `source_path` the file
    it was copied from, and `source_changed` whether that file now differs from the copy (None when
    it is gone). `valid` is False when the workflow does not load as `dop run` loads it; its
    structure then comes from a lenient read and `modules` and `outputs` hold what still parses.
    `flow_order` lists every flow in the order a run reaches it, `unreached` the flows nothing runs.
    `issues` holds what `dop validate` reports, with the policy's findings when a policy is read.
    `board` holds what the workflow reads of the task board and writes to it, None when its
    `tasks`, `intake` or `units` block does not load. `policy` names the policy read, `policy_error` why it did not read; `routes` holds each agent
    module's routing by module name, `experiments` the policy's experiments."""

    path: str
    sha256: str
    workflow_dir: str
    run_id: str | None = None
    source_path: str | None = None
    source_changed: bool | None = None
    valid: bool = True
    workflow: WorkflowRead
    flow_order: list[str] = Field(default_factory=list)
    unreached: list[str] = Field(default_factory=list)
    modules: dict[str, ModuleRead] = Field(default_factory=dict)
    outputs: list[OutputRead] = Field(default_factory=list)
    issues: list[IssueRead] = Field(default_factory=list)
    board: BoardRead | None = None
    policy: str | None = None
    policy_error: str | None = None
    routes: dict[str, ModuleRouteRead] = Field(default_factory=dict)
    experiments: dict[str, ExperimentRead] = Field(default_factory=dict)


def _board_read(tasks: TaskConfig, intake: IntakeConfig, units: UnitConfig) -> BoardRead:
    transitions = []
    for event in TaskTransitions.model_fields:
        write = tasks.transitions.for_event(event)  # type: ignore[arg-type]
        if write is not None:
            transitions.append(
                TransitionRead(
                    event=event, to=write.to, add_labels=list(write.labels.add),
                    remove_labels=list(write.labels.remove), comment=write.comment,
                )
            )
    return BoardRead(
        provider=tasks.provider,
        installed=tasks.provider in available_task_providers(),
        options=dict(tasks.options),
        intake_status=list(intake.status),
        intake_labels=list(intake.labels),
        intake_exclude_labels=list(intake.exclude_labels),
        units_by=units.by,
        units_label_prefix=units.label_prefix,
        conflict_rule=tasks.conflict_rule,
        blocked_label=tasks.blocked_label,
        transitions=transitions,
        comment_steps=list(dict.fromkeys(c.node for c in tasks.comments)),
    )


def _lenient_board(data: dict[str, Any]) -> BoardRead | None:
    """The board read of a workflow that does not load, when its own blocks still do."""
    try:
        tasks = TaskConfig.model_validate(data.get("tasks") or {}, context={UNCHECKED_PLUGINS: True})
        intake = IntakeConfig.model_validate(data.get("intake") or {})
        units = UnitConfig.model_validate(data.get("units") or {})
    except ValidationError:
        return None
    return _board_read(tasks, intake, units)


_PLACE = re.compile(r"flow '([^']+)'(?: step '([^']+)')?|module '([^']+)'")


def _load_issues(
    exc: ValidationError, data: dict[str, Any], layers: Sequence[WorkflowLayer] = ()
) -> list[IssueRead]:
    """The errors of a workflow that does not load, each placed at the flow and step or the module
    its location or its message names; for a workflow with `extends`, its `layers` say which files
    state the key."""
    issues: list[IssueRead] = []
    flows = data.get("flows") if isinstance(data.get("flows"), dict) else {}
    for err in exc.errors():
        loc = [str(part) for part in err["loc"]]
        message = str(err["msg"]).removeprefix("Value error, ")
        where = ".".join(loc)
        flow = step = module = None
        if len(loc) >= 2 and loc[0] == "modules":
            module = loc[1]
        elif len(loc) >= 2 and loc[0] == "flows":
            flow = loc[1]
            raw = flows.get(flow) if flows else None
            raw = raw.get("steps") if isinstance(raw, dict) else raw
            index = int(loc[2]) if len(loc) >= 3 and loc[2].isdigit() else None
            if isinstance(raw, list) and index is not None and index < len(raw) and isinstance(raw[index], dict):
                entry = raw[index]
                step = str(entry.get("id") or entry.get("use") or entry.get("run") or index)
        elif not loc and (found := _PLACE.search(message)):
            flow, step, module = found.group(1), found.group(2), found.group(3)
        note = stated_in(layers, err["loc"], message) if layers else ""
        message = (f"{where}: {message}" if where else message) + note
        issues.append(IssueRead(severity="error", message=message, flow=flow, step=step, module=module))
    return issues


def _modules_read(
    wf_modules: dict[str, ModuleSpec], flows: dict[str, list[StepRead]], prompt_dirs: Sequence[Path]
) -> dict[str, ModuleRead]:
    from dopflow.validation import prompt_text, resume_prompt_text

    template = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
    modules: dict[str, ModuleRead] = {}
    for name, mod in wf_modules.items():
        text = prompt_text(mod, prompt_dirs)
        resume = resume_prompt_text(mod, prompt_dirs)
        names = set(template.findall(text or "")) | set(template.findall(resume or "")) | set(template.findall(mod.cmd or ""))
        used_by = [f"{flow}/{step.step_id}" for flow, steps in flows.items() for step in steps if step.module == name]
        called_by = [
            f"{flow}/{step.step_id}"
            for flow, steps in flows.items()
            for step in steps
            if any(edge is not None and name in {edge.call, edge.then} for edge in (step.on_fail, step.on_findings))
        ]
        modules[name] = ModuleRead(
            name=name,
            type=mod.type,
            description=mod.description,
            access=mod.access,
            requires=mod.requires,
            cmd=mod.cmd,
            prompt=mod.prompt,
            prompt_file=bool(mod.prompt) and any(prompt_files(mod.prompt or "", prompt_dirs, template=mod.prompt or "")),
            prompt_text=text,
            resume_prompt=mod.resume_prompt,
            resume_prompt_file=bool(mod.resume_prompt) and any(prompt_files(mod.resume_prompt or "", prompt_dirs, template=mod.resume_prompt or "")),
            resume_prompt_text=resume,
            prompt_source=mod.prompt_source,
            session=mod.session,
            lock=mod.lock,
            interactive=mod.interactive,
            park_on_exit=mod.park_on_exit,
            retry_on_exit=RetryOnExitRead(**mod.retry_on_exit.model_dump()) if mod.retry_on_exit else None,
            residual_findings=mod.residual_findings,
            outputs=[
                OutputDeclRead(
                    key=key,
                    optional=key in mod.optional_outputs,
                    enum=mod.output_enums.get(key),
                    record=key in mod.recorded_outputs,
                )
                for key in mod.outputs
            ],
            placeholders=sorted(names),
            used_by=used_by,
            called_by=called_by,
        )
    return modules


def _outputs_read(wf: WorkflowSpec, prompts: dict[str, str | None]) -> list[OutputRead]:
    from dopflow.validation import output_readers, unread_exemption

    found: dict[str, OutputRead] = {}
    for name, mod in wf.modules.items():
        for key in mod.outputs:
            entry = found.setdefault(key, OutputRead(key=key))
            entry.modules.append(name)
            exempt = unread_exemption(mod, key)
            if exempt is not None and entry.exempt is None:
                entry.exempt = exempt
    for flow, steps in wf.flows.items():
        for step in steps:
            delivered = [step.into] if step.type == "file-tasks" and step.into else []
            if step.type == "pool":
                delivered = [f"{step.step_id}.landed", f"{step.step_id}.not_landed"]
            for key in delivered:
                found.setdefault(key, OutputRead(key=key)).steps.append(f"{flow}/{step.step_id}")
    readers = output_readers(wf, prompts, list(found))
    for key, entry in found.items():
        entry.readers = [OutputReaderRead(**vars(reader)) for reader in readers[key]]
        entry.unread = bool(entry.modules) and not entry.readers and entry.exempt is None
    return list(found.values())


def _routes_read(wf: WorkflowSpec, policy: PolicySpec) -> dict[str, ModuleRouteRead]:
    from dopflow.routing import PolicyRouter
    from dopflow.validation import module_request

    router = PolicyRouter(policy)
    routes: dict[str, ModuleRouteRead] = {}
    for name, mod in wf.modules.items():
        if mod.type != "agent":
            continue
        kind, tiers, untiered = module_request(mod, policy)
        read = ModuleRouteRead(kind=kind, requires=mod.requires)
        for tier in [*tiers, None] if untiered else tiers:
            req = RouteRequest(kind=kind, tier=tier)
            entry = TierRouteRead(tier=tier, experiments=router.experiments_of(req))
            try:
                key, accounts, prefer = router.resolve_route(req)
            except NoRoute as exc:
                entry.error = str(exc)
                read.tiers.append(entry)
                continue
            entry.route, entry.prefer = key, prefer

            def _account_reads(names: list[str], request: RouteRequest = req) -> list[AccountRouteRead]:
                items: list[AccountRouteRead] = []
                for account_name in names:
                    account = policy.accounts.get(account_name)
                    if account is None:
                        continue
                    model, effort = router.session_model(
                        account.harness,
                        router.model_for(account_name, request),
                        request,
                        router.effort_for(account_name, request),
                    )
                    items.append(
                        AccountRouteRead(
                            account=account_name,
                            harness=account.harness,
                            model=model,
                            effort=effort,
                            opt_in=account.opt_in,
                            automatic=router.routes_automatically(account),
                        )
                    )
                return items

            entry.accounts = _account_reads(accounts)
            route_spec = policy.routes.get(key) if key is not None else None
            if route_spec is not None:
                entry.fallback = _account_reads(route_spec.fallback)
                for prev_account, branch in route_spec.after.items():
                    entry.after[prev_account] = AfterRouteRead(
                        prefer=branch.prefer or prefer,
                        accounts=_account_reads(branch.accounts),
                        fallback=_account_reads(branch.fallback),
                    )
            read.tiers.append(entry)
        routes[name] = read
    return routes


def _read_workflow_file(
    path: Path,
    workflow_dir: Path,
    policy_path: Path | None,
    *,
    run_id: str | None = None,
    source: Path | None = None,
    extends: Sequence[str] | None = None,
) -> WorkflowFileRead:
    """`read_workflow` of `path`; with `run_id`, `path` is the copy that run journaled of `source`,
    and `extends` the base files it names."""
    # dopflow.validation and dopflow.routing import the engine, which imports this module
    from dopflow.validation import all_prompt_texts, arm_flows, validate_policy, validate_workflow

    try:
        if run_id is None:
            document = read_document(path)
        else:  # merged and expanded when the run started
            raw = path.read_bytes()
            data = yaml.safe_load(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise TypeError(f"{path}: expected a YAML mapping")
            document = WorkflowDocument(data=data, source=raw)
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    data = document.data
    bases = document.bases if run_id is None else tuple(Path(base) for base in extends or ())
    prompt_dirs = tuple(dict.fromkeys((workflow_dir, *(base.parent for base in bases))))
    lenient = workflow_read(data)
    read = WorkflowFileRead(
        path=str(path),
        sha256=hashlib.sha256(document.source).hexdigest(),
        workflow_dir=str(workflow_dir),
        run_id=run_id,
        source_path=str(source) if source is not None else None,
        workflow=lenient,
    )
    if source is not None:
        now = current_source(source) if source.is_file() else None
        read.source_changed = hashlib.sha256(now).hexdigest() != read.sha256 if now is not None else None
    try:
        wf = (
            workflow_of(document, context={UNCHECKED_PLUGINS: True})
            if run_id is None
            else journaled_workflow_spec(document.source, extends or (), context={UNCHECKED_PLUGINS: True})
        )
    except (ValidationError, WorkflowFileError) as exc:
        cause = exc if isinstance(exc, ValidationError) else exc.__cause__
        assert isinstance(cause, ValidationError)
        read.valid = False
        read.issues = _load_issues(cause, data, document.layers)
        read.board = _lenient_board(data)
        modules: dict[str, ModuleSpec] = {}
        for name, entry in (data.get("modules") or {}).items():
            try:
                modules[str(name)] = ModuleSpec.model_validate(entry)
            except ValueError:
                continue
        read.modules = _modules_read(modules, lenient.flows, prompt_dirs)
        read.flow_order = list(lenient.flows)
        return read

    if wf.tasks.provider not in available_task_providers():
        read.issues.append(
            IssueRead(
                severity="warning",
                message=(
                    f"tasks.provider: task provider '{wf.tasks.provider}' is not installed here, so its "
                    "options stay unchecked and `dop validate` here refuses the workflow"
                ),
            )
        )
    read.board = _board_read(wf.tasks, wf.intake, wf.units)
    policy: PolicySpec | None = None
    policy_error: str | None = None
    if policy_path is not None:
        try:
            policy = load_policy(policy_path, unchecked_plugins=True)
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            policy_error = str(exc)
    report = validate_workflow(wf, workflow_dir, arm_flows=arm_flows(policy) if policy else ())
    read.issues += [IssueRead(**vars(issue)) for issue in report.issues]
    read.modules = _modules_read(wf.modules, lenient.flows, prompt_dirs)
    read.outputs = _outputs_read(wf, all_prompt_texts(wf, workflow_dir))
    reached = wf.reached_flows()
    read.flow_order = wf.flow_order()
    read.unreached = [flow for flow in read.flow_order if flow not in reached]
    if policy_path is None:
        return read
    read.policy = str(policy_path)
    if policy is None:
        read.policy_error = policy_error
        return read
    read.experiments = {name: _experiment(name, spec) for name, spec in policy.experiments.items()}
    read.routes = _routes_read(wf, policy)
    read.issues += [IssueRead(**vars(issue)) for issue in validate_policy(wf, policy).issues]
    return read


def read_workflow(path: Path, policy_path: Path | None = None) -> WorkflowFileRead:
    """The workflow file at `path` for review: its structure and descriptions, its modules with
    their prompt templates read from the files next to it, which steps read each output, what
    `dop validate` reports, what it reads of the task board and writes to it, and with `policy_path`
    how the policy routes each agent module. A task
    provider that is not installed here leaves the workflow readable, with a warning.

    Raises:
        OSError: the file cannot be read.
        ValueError: the file is no YAML, a file it `extends` is missing or forms a cycle, or a
            variable it names is unset.
        TypeError: the file holds no YAML mapping.
    """
    return _read_workflow_file(path, path.resolve().parent, policy_path)


def read_journaled_workflow(runs_dir: Path, run_id: str, policy_path: Path | None = None) -> WorkflowFileRead | None:
    """The workflow run `run_id` journaled at its latest start, read as `read_workflow` reads a file.
    The journal keeps a copy of the workflow only, merged for a workflow with `extends`: the prompt templates come from the files
    next to the file the copy was taken from, as they are now. None when the run journaled no
    workflow or its copy is gone.

    Raises:
        LookupError: `run_id` names no run under `runs_dir`.
        ValueError: the copy is no YAML.
        TypeError: the copy holds no YAML mapping.
    """
    run_dir = _run_dir(runs_dir, run_id)
    started = [ev for ev in EventJournal(run_dir).read_events() if isinstance(ev, RunStartedEvent) and ev.workflow_file]
    if not started or started[-1].workflow_file is None:
        return None
    source = started[-1].workflow_file
    copy = (run_dir / source.copy_path).resolve()
    if not copy.is_relative_to(run_dir.resolve()) or not copy.is_file():
        return None
    original = Path(source.path)
    return _read_workflow_file(
        copy, original.parent, policy_path, run_id=run_id, source=original, extends=source.extends
    )
