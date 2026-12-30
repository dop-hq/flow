"""`StepEngine`: a run of one task through the entry flow (or, as a unit run of a wave, through
its pool's flow) and the land flow, with crash-resume, and the run's outcome."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import inspect
import logging
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Self, cast

from pydantic import BaseModel, Field

from dopflow import __version__
from dopflow.actor import Actor, git_actor
from dopflow.choices import HarnessSwitchMode, PoolIntake, PoolOrder
from dopflow.engine.agent import AgentMixin, HarnessFactory
from dopflow.engine.context import ContextMixin, render_template
from dopflow.engine.edges import _FAILURE_KEYS, EdgeMixin, _findings_key, truncate_tail
from dopflow.engine.errors import (
    IntakeRefused,
    ResumeConfigChanged,
    _FlowFailure,
    _raise_if_parked,
    _RunParked,
    _TaskParked,
)
from dopflow.engine.file_tasks import FileTasksMixin
from dopflow.engine.landing import LandingMixin
from dopflow.engine.locks import TrackedLock
from dopflow.engine.nodes import ExecRunner, NodeMixin, default_exec_runner
from dopflow.engine.parallel import ParallelMixin
from dopflow.engine.plan import ResumePlanItem, _describe_resume_plan
from dopflow.engine.reconcile import BoardWritesMixin
from dopflow.engine.resume_config import diff_run_config, module_fingerprint, unaccepted_changes
from dopflow.engine.routing import RoutingMixin, SleepFn
from dopflow.engine.run_files import (
    _journal_source_changes,
    _keep_source,
    _running_code_checkout,
    _task_as_read,
    journaled_spec,
)
from dopflow.engine.run_state import LiveRun, UnitLink, WaveInfo, met_agent_criteria
from dopflow.engine.silence import DEFAULT_SILENT_STEP_AFTER_MIN, SilenceClock, SystemClock
from dopflow.engine.wave import UnitEnd, WaveMixin, _WaveStateFile
from dopflow.harnesses import build_harness, resolve_harness
from dopflow.journal import (
    BoardTransitionEvent,
    ConfigChange,
    EventJournal,
    JournalEvent,
    LandSkippedEvent,
    MetCriteria,
    NodeCompletedEvent,
    NodeStartedEvent,
    OwedTransition,
    PassEndedEvent,
    ReplayLog,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RoundsCarriedEvent,
    RoundsResetEvent,
    RunCompletedEvent,
    RunStartedEvent,
    RunState,
    StartDroppedEvent,
    SwitchTakenEvent,
    UnitPlannedEvent,
    WhenEvaluatedEvent,
    WorkDiscardedEvent,
    carried_to_wave_lane,
    find_resumable_run,
    kept_lane_tasks,
    lane_is_gone,
    latest_pass,
    lost_passes,
    lost_under_way,
    new_run_id,
    node_key,
    reconstruct_state,
    run_hold,
    run_segments_ms,
)
from dopflow.moves import spend_move
from dopflow.ownership import lane_lock, run_lock
from dopflow.protocols import (
    Notifier,
    RunnerAdapter,
    SandboxProvider,
    Task,
    TaskPark,
    TaskProvider,
    Workspace,
    WorkspaceProvider,
)
from dopflow.resets import spend_reset
from dopflow.routing import PolicyRouter
from dopflow.rules import IntakeFilter, Rules, filtered
from dopflow.schema import EdgeSpec, ModuleSpec, StepSpec, TaskEvent, WorkflowSpec
from dopflow.slots import machine_slots
from dopflow.terminal import Terminal
from dopflow.unit_plan import PLAN_KEY, LeftOut, PlanRefused, check_plan, parse_plan

logger = logging.getLogger(__name__)


def _latest_task_commit(events: list[JournalEvent], task_id: str) -> str | None:
    """Latest lane commit recorded for `task_id` in `events` (`node_completed.head` or
    `rounds_carried.commit`); cleared by `work_discarded` or `rounds_reset`."""
    commit: str | None = None
    for ev in events:
        if getattr(ev, "task_id", None) != task_id:
            continue
        if isinstance(ev, NodeCompletedEvent) and ev.head:
            commit = ev.head
        elif isinstance(ev, RoundsCarriedEvent) and ev.commit:
            commit = ev.commit
        elif isinstance(ev, WorkDiscardedEvent | RoundsResetEvent):
            commit = None
    return commit


class RunOutcome(BaseModel):
    run_id: str
    ok: bool
    resumed: bool = False
    parked: bool = False  # the run ended interrupted on an account limit; `dop resume` continues it
    parked_account: str | None = None  # the account a parked run waits for
    parked_until: int | None = None  # when that account frees up, epoch seconds
    # a node delivered `task.park`: the run ended, neither ok nor failed, and the task waits for a person
    task_park: TaskPark | None = None
    error: str | None = None
    # board transitions of this run that could not be written, apart from how the run ended
    board_error: str | None = None
    board_pending: dict[str, str] = Field(default_factory=dict)  # per task, the status a failed write left out
    landed: bool = False  # the land flow ran to its end: the lane landed on its base
    landed_tasks: list[str] = Field(default_factory=list)  # the tasks whose pass the land flow landed
    met_criteria: dict[str, MetCriteria] = Field(default_factory=dict)  # per task, met agent criteria from its pass
    events_path: Path
    state: RunState
    resume_plan: list[ResumePlanItem] = Field(default_factory=list)
    resume_changes: list[ConfigChange] = Field(default_factory=list)


class StepEngine(
    ContextMixin, NodeMixin, AgentMixin, RoutingMixin, EdgeMixin, LandingMixin, BoardWritesMixin, FileTasksMixin,
    ParallelMixin,
    WaveMixin,
):
    """Executes a `WorkflowSpec` for one task, or as a wave run (`run_wave`), with journaled
    crash-resume.

    The run and the walk through a flow live here; each mixin holds one more job of the engine."""

    def __init__(
        self,
        workflow: WorkflowSpec,
        *,
        runs_dir: Path,
        router: PolicyRouter | None = None,
        tasks: TaskProvider | None = None,
        workspace: WorkspaceProvider | None = None,
        harness_factory: HarnessFactory | None = None,
        exec_runner: ExecRunner | None = None,
        sleep_fn: SleepFn | None = None,
        workflow_dir: Path | None = None,
        base_ref: str = "HEAD",
        harness_override: str | None = None,
        on_harness_switch: HarnessSwitchMode | None = None,
        order: PoolOrder | None = None,
        intake_mode: PoolIntake | None = None,
        concurrency: int | None = None,
        on_resume_plan: Callable[[list[ResumePlanItem]], None] | None = None,
        on_journal_event: Callable[[JournalEvent], None] | None = None,
        rules: Rules | None = None,
        intake_filters: Sequence[IntakeFilter] = (),
        land: bool = True,
        sandbox: SandboxProvider | None = None,
        withheld: list[str] | None = None,
        workflow_path: Path | None = None,
        read_only: str | None = None,
        policy_path: Path | None = None,
        terminal: Terminal | None = None,
        installed_harnesses: list[str] | None = None,
        locks: dict[str, int] | None = None,
        notifiers: list[Notifier] | None = None,
        accept_changes: bool = False,
        silent_step_after_min: int | None = None,
        silence_clock: SilenceClock | None = None,
        tasks_for: Callable[[WorkflowSpec], TaskProvider | None] | None = None,
    ) -> None:
        self.workflow = workflow
        # the task provider of another workflow, for a run that continues on its journaled one
        self._tasks_for = tasks_for
        # the files the workflow and policy were loaded from; each start of a run hashes and copies
        # the workflow and policy text the engine parsed
        self.workflow_path = workflow_path
        # the workflow text `workflow` was parsed from; for a spec built in code, the file as it
        # reads when the engine is built
        self.workflow_source: bytes | None = workflow.source
        if self.workflow_source is None and workflow_path is not None:
            self.workflow_source = workflow_path.read_bytes()
        _running_code_checkout()  # the commit of the code as imported, before the checkout moves on
        self.policy_path = policy_path
        # the policy text the router's policy was parsed from; for a policy built in code, the file
        # as it reads when the engine is built
        self.policy_source: bytes | None = getattr(getattr(router, "spec", None), "source", None)
        if self.policy_source is None and policy_path is not None:
            self.policy_source = policy_path.read_bytes()
        # the provider policy.yaml selects under `enforcement.sandbox`; None (`none`) wraps nothing
        self.sandbox = sandbox
        # the notifiers policy.yaml names; they receive round and run events
        self.notifiers: list[Notifier] = list(notifiers or [])
        # credential variables isolated nodes run without; None leaves credentials alone
        self.withheld = withheld
        # policy.yaml `enforcement.read_only`: `disposable-checkout` runs read-only nodes in a
        # throwaway copy of their lane
        self.read_only = read_only
        # `--intake`: what narrows the workflow's intake; the rules before it are `_base_rules`
        self.intake_filters = tuple(intake_filters)
        self._base_rules: Rules = rules or workflow.rules()
        self.rules: Rules = filtered(self._base_rules, self.intake_filters)
        self.runs_dir = runs_dir.resolve()  # runners start in the lane worktree; hand them absolute paths
        self.router = router
        self.tasks = tasks
        self.workspace = workspace
        self.harness_factory: HarnessFactory = harness_factory or build_harness
        self.exec_runner: ExecRunner = exec_runner or default_exec_runner
        self.sleep_fn: SleepFn = sleep_fn or asyncio.sleep
        # policy.yaml `policy.silent_step_after_min`: a step silent for longer is reported; 0: never
        if silent_step_after_min is None:
            silent_step_after_min = (
                router.spec.policy.silent_step_after_min if router is not None else DEFAULT_SILENT_STEP_AFTER_MIN
            )
        self.silent_step_after_min = silent_step_after_min
        self.silence_clock: SilenceClock = silence_clock or SystemClock()
        self.workflow_dir = workflow_dir or Path.cwd()
        self.base_ref = base_ref
        self.harness_override = harness_override
        # the registered harnesses a run without policy picks from; None reads the entry points
        self.installed_harnesses = installed_harnesses
        self._default_harness: str | None = None
        self.on_harness_switch = on_harness_switch
        # `--order`: the start order of a wave run's pools over their `order:`; None leaves each pool's own
        self.order = order
        # `--intake-mode`: whether pools over the wave's units take in what the intake admits while they
        # run, over their `intake:`; None leaves each pool's own
        self.intake_mode = intake_mode
        if concurrency is not None and concurrency < 1:
            raise ValueError(f"concurrency must be at least 1, got {concurrency}")
        # `--concurrency`: unit runs at once per pool over each pool's `concurrency:`; None leaves each pool's own
        self.concurrency = concurrency
        self.on_resume_plan = on_resume_plan
        self.accept_changes = accept_changes
        # the terminal interactive exec nodes take turns on; while one has it, the journal observer
        # (the `--log` printer) waits, and a scheduler keeps this wrapped observer as its outer one
        self.terminal = terminal or Terminal()
        self.on_journal_event = self.terminal.defer(on_journal_event) if on_journal_event else None
        self._harnesses: dict[str, RunnerAdapter] = {}
        # `scheduler.land` runs after the entry flow ends ok, unless `land` is False (`--no-land`)
        self.land = land
        # lock counts per name from policy.yaml `locks:`; an unlisted lock counts 1
        raw_locks = locks if locks is not None else (router.spec.locks if router is not None else {})
        for lock_name, count in raw_locks.items():
            if isinstance(count, bool) or count < 1:
                raise ValueError(f"locks['{lock_name}'] must be at least 1, got {count!r}")
        self.lock_counts: dict[str, int] = dict(raw_locks)
        # the slots the dop processes of this machine share, for the locks `locks:` lists
        self.slots = machine_slots()
        # named semaphores of `lock:`, shared by every lane this engine runs
        self._locks: dict[str, TrackedLock] = {}
        # per-target-branch locks serialising concurrent unit `scheduler.land` runs in a wave
        self._land_locks: dict[tuple[Path | None, str], TrackedLock] = {}
        # engine-wide lock serialising live board writes across parallel lanes
        self._board_lock: threading.Lock = threading.Lock()
        # the wave of each wave run and unit run this engine runs, by run id
        self._wave_by_run: dict[str, WaveInfo] = {}
        # the id and task IDs of the unit each unit run of this engine works on, by run id
        self._unit_by_run: dict[str, tuple[str, list[str]]] = {}
        # the tasks of each unit run as read when it started, the package its current pass runs
        # (lead first), and the flow each task's pass walks, by run id
        self._unit_members_by_run: dict[str, list[Task]] = {}
        self._package_by_run: dict[str, list[Task]] = {}
        self._unit_flows_by_run: dict[str, dict[str, str]] = {}
        # the state file and the ended units of the wave run this engine runs
        self._wave_state: _WaveStateFile | None = None
        self._wave_units_ended: list[UnitEnd] = []
        # the failed-unit transitions of closed unit runs, which the wave run's end owes
        self._wave_owed_closed: list[OwedTransition] = []
        # how often a running wave reads the quota windows again for `scheduler.json`
        self.wave_state_refresh_s: float = 10.0
        # how often a running pool polls `wave_commands.jsonl` and `moves.jsonl`
        self.wave_poll_s: float = 0.5
        # how often a pool with `intake: live` and a free lane reads the board for new units
        self.intake_poll_s: float = 60.0
        # whether the wave run this engine runs was started with `--only`
        self._wave_only: bool = False

    def default_harness(self) -> str:
        """The harness a run without policy uses (`resolve_harness`); raises ValueError when
        `--harness` is missing and not exactly one harness is installed."""
        if self._default_harness is None:
            self._default_harness = resolve_harness(self.harness_override, self.installed_harnesses)
        return self._default_harness

    def actor(self) -> Actor | None:
        """Who acts, when the workflow sets `journal.actor`; raises `ActorMissing` when git config
        in the repo the run works on lacks `user.name` or `user.email`."""
        return git_actor(self.workflow_dir) if self.workflow.journal.actor else None

    def _module_fingerprint(
        self,
        mod: ModuleSpec,
        *,
        cwd: Path | None = None,
        prompt_ref: str | None = None,
        resume_prompt_ref: str | None = None,
    ) -> str:
        return module_fingerprint(
            mod,
            self.workflow_dir,
            base_dirs=self.workflow.prompt_dirs(self.workflow_dir)[1:],
            cwd=cwd,
            prompt_ref=prompt_ref,
            resume_prompt_ref=resume_prompt_ref,
        )

    def _continuing(self, journal: EventJournal) -> Self:
        """The engine that continues the run of `journal`: this one, or, for a run of a workflow with
        `extends` whose files now merge differently, a copy that runs the workflow the run started
        with. The copy shares this engine's locks and caches."""
        spec = journaled_spec(journal.run_dir, journal.read_events()) if journal.events_path.is_file() else None
        if spec is None or spec.source == self.workflow_source:
            return self
        engine = copy.copy(self)
        engine.workflow = spec
        engine.workflow_source = spec.source
        engine._base_rules = spec.rules()
        engine.rules = filtered(engine._base_rules, engine.intake_filters)
        board = (spec.tasks, spec.intake, spec.units)
        if self._tasks_for is not None and board != (self.workflow.tasks, self.workflow.intake, self.workflow.units):
            engine.tasks = self._tasks_for(spec)
        return engine

    def _with_intake(self, intake_filters: tuple[IntakeFilter, ...]) -> Self:
        """A copy of this engine that narrows the intake by `intake_filters`, sharing its locks and
        caches."""
        engine = copy.copy(self)
        engine.intake_filters = intake_filters
        engine.rules = filtered(engine._base_rules, intake_filters)
        return engine

    def _resume_changes(
        self, events: list[JournalEvent], *, task: Task | None, lane: str, base: str
    ) -> list[ConfigChange]:
        wf_sha = (
            hashlib.sha256(self.workflow_source).hexdigest()
            if self.workflow_path is not None and self.workflow_source is not None
            else None
        )
        pol_sha = (
            hashlib.sha256(self.policy_source).hexdigest()
            if self.policy_path is not None and self.policy_source is not None
            else None
        )
        code_commit, _ = _running_code_checkout()
        lane_cwd: Path | None = None
        if self.workspace is not None and hasattr(self.workspace, "describe"):
            desc = self.workspace.describe(lane, base)
            if desc.exists:
                lane_cwd = desc.path
        elif self.workspace is None:
            lane_cwd = self.workflow_dir
        return diff_run_config(
            events,
            self.workflow,
            workflow_dir=self.workflow_dir,
            runs_dir=self.runs_dir,
            workflow_sha256=wf_sha,
            policy_sha256=pol_sha,
            dopflow_version=__version__,
            dopflow_commit=code_commit,
            cwd=lane_cwd,
            task=task,
            read_task=self._read_task,
        )

    def _accept_command(self, *, only_task: str | None, wave: bool) -> str:
        wf_arg = str(self.workflow_path) if self.workflow_path is not None else "workflow.yaml"
        if wave or only_task is None:
            return f"dop resume {wf_arg} --accept-changes"
        return f"dop run {wf_arg} --only {only_task} --accept-changes (or dop resume {wf_arg} --accept-changes)"

    def _render_land_branch(self, ctx: dict[str, Any]) -> str | None:
        """The rendered `scheduler.land_branch`, or None when the workflow names none."""
        template = self.workflow.scheduler.land_branch
        if template is None:
            return None
        rendered = render_template(template, ctx).strip()
        if not rendered:
            raise ValueError(f"scheduler.land_branch '{template}' rendered empty")
        return rendered

    def _acquire_land_branch(self, branch: str, base_ref: str) -> Workspace:
        """Acquire the worktree of integration branch `branch`, cut from `base_ref` when absent."""
        if self.workspace is None:
            return Workspace(lane=f"branch-{branch}", path=self.workflow_dir, branch=branch, base_name=base_ref)
        acquire_branch = getattr(self.workspace, "acquire_branch", None)
        if acquire_branch is not None:
            return cast(Workspace, acquire_branch(branch, base_ref))
        ws = self.workspace.acquire(f"branch-{branch}", base_ref)
        return ws.model_copy(update={"branch": branch})

    async def run(
        self,
        *,
        only_task: str,
        run_id: str | None = None,
        unit: UnitLink | None = None,
        resume: bool = False,
    ) -> RunOutcome:
        """Run `only_task` through the entry flow and the land flow, or resume its interrupted run
        (`find_resumable_run`, which `resume` turns to the rules of `dop resume`).

        `only_task` is any spelling of the id the board knows: the lane, the journal and every board
        write name it as the board spells it, and an id the board does not know raises `KeyError`
        before a run or a lane exists.

        With `unit`, the run is a unit run of a wave: a fresh run, or with `run_id` the unit run its
        pool continues after an account's reset, through the pool's flow instead of the entry flow,
        on a lane cut from the wave lane's head, reading the wave's outputs, landing on the wave
        lane through the land flow; it ends ok with `success`, as the wave applies `landed` once it
        lands itself. However the run ends, its board writes are committed (`_commit_board`).

        The call owns the task's lane and the run until it returns; when another process owns either,
        it raises `OwnedElsewhere` and journals nothing."""
        if unit is None:  # a unit run's id is the one its pool formed from the board's tasks
            only_task = self._read_task(only_task).id
        reason = f"dopflow run of {only_task}"
        with contextlib.ExitStack() as owned:
            lane_owner = owned.enter_context(lane_lock(self.runs_dir, f"lane-{only_task}"))

            def own(owned_run: str) -> None:
                owned.enter_context(run_lock(self.runs_dir, owned_run))
                lane_owner.note(run_id=owned_run)

            try:
                outcome = await self._run(only_task=only_task, run_id=run_id, unit=unit, resume=resume, own=own)
                reason = f"dopflow run {outcome.run_id}"
                return outcome
            finally:
                self._commit_board(reason, scope="unit" if unit is not None else "run")

    def _commit_board(self, reason: str, *, scope: Literal["run", "unit", "wave"] = "run") -> None:
        """Let a task provider with `commit_writes` commit the board writes of an ended run. A
        failure logs a warning and leaves the run's outcome alone."""
        commit_writes = getattr(self.tasks, "commit_writes", None)
        if commit_writes is None:
            return
        try:
            with self._board_lock:
                params = inspect.signature(commit_writes).parameters
                if "scope" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    commit_writes(reason, scope=scope)
                else:
                    commit_writes(reason)
        except Exception as exc:  # noqa: BLE001 - best effort: the writes are on the board already
            logger.warning("the board writes of the %s stay uncommitted: %s", reason, exc)

    async def _run(
        self,
        *,
        only_task: str,
        run_id: str | None,
        unit: UnitLink | None,
        resume: bool = False,
        own: Callable[[str], None],
    ) -> RunOutcome:
        """`run` without the board commit at its end; `own` takes the ownership of a run, before
        its journal is read."""
        if self.router is None:
            self.default_harness()  # stops before the first node when no harness resolves
        actor = self.actor()
        started_monotonic = time.monotonic()
        # the tasks one run works through, one pass each: a unit of several tasks, else the one task
        task_ids = list(unit.tasks) if unit is not None and unit.tasks else [only_task]
        task = self._read_task(task_ids[0])
        # a unit of several tasks with a `split:` module plans its packages before its first pass
        split = unit.split if unit is not None and len(task_ids) > 1 else None

        journal: EventJournal | None = None
        resumed = False
        replay = ReplayLog()
        resume_plan: list[ResumePlanItem] = []
        resume_changes: list[ConfigChange] = []
        unaccepted: list[ConfigChange] = []
        state_before: RunState | None = None
        events_before: list[JournalEvent] = []

        if run_id is not None:
            own(run_id)
            journal = EventJournal(self.runs_dir / run_id)
            if journal.events_path.exists():
                events_before = journal.read_events()
                state_before = journal.reconstruct()
                if state_before.status == "closed":
                    raise RuntimeError(f"run {run_id} is closed and cannot be continued")
                if state_before.status != "completed":
                    hold = run_hold(self.runs_dir, journal, resume=False) if unit is None else None
                    if hold is not None:
                        # `dop close` takes no run that already ended
                        interrupted = state_before.status == "interrupted"
                        close = f"; close it with dop close {run_id}" if interrupted else ""
                        raise RuntimeError(f"run {run_id} is not continued, as {hold.note} after it{close}")
                    resumed = True
                    replay = journal.replay_log()
        elif unit is None:
            existing = find_resumable_run(
                self.runs_dir,
                workflow=self.workflow.name,
                only_task=task.id,
                workflow_path=self.workflow_path,
                resume=resume,
            )
            if existing is not None:
                own(existing.run_id)
                # `dop close` may have closed it since it was found
                if existing.reconstruct().status != "interrupted":
                    raise RuntimeError(f"run {existing.run_id} is closed and cannot be continued")
                journal = existing
                resumed = True
                events_before = journal.read_events()
                state_before = journal.reconstruct()
                replay = journal.replay_log()

        if resumed and journal is not None and (engine := self._continuing(journal)) is not self:
            try:
                return await engine._run(only_task=only_task, run_id=journal.run_id, unit=unit, own=lambda _: None)
            finally:
                if engine.tasks is not self.tasks:
                    engine._commit_board(f"dopflow run {journal.run_id}", scope="unit" if unit is not None else "run")

        lane = f"lane-{only_task}"
        base = self.base_ref if unit is None else unit.wave_ws.branch or unit.wave_ws.base_name or self.base_ref
        # a resume keeps what the first start of its pass was given, such as the base it resolved,
        # whatever the base checkout is on now
        first_start = (
            next((e for e in latest_pass(events_before) if isinstance(e, RunStartedEvent)), None) if resumed else None
        )
        run_base = self._journaled_base(first_start) if unit is None else None
        if run_base is not None:
            base = run_base.commit or run_base.name
        if resumed and state_before is not None and journal is not None:
            resume_changes = self._resume_changes(events_before, task=task, lane=lane, base=base)
            unaccepted = unaccepted_changes(events_before, resume_changes)
            change_action: Literal["warn", "stop", "accept"] = "warn"
            if self.workflow.resume.on_change == "stop" and unaccepted:
                change_action = "accept" if self.accept_changes else "stop"
            elif self.accept_changes and unaccepted:
                change_action = "accept"
            resume_plan = _describe_resume_plan(
                state_before,
                router=self.router,
                harness_override=self.harness_override,
                on_harness_switch=self.on_harness_switch,
                changes=resume_changes,
                change_action=change_action,
            )

        if not resumed and self.tasks is not None:
            reason = self.rules.intake(task)
            if reason is not None:
                raise IntakeRefused(
                    f"{task.id} not admitted by intake: {reason}; "
                    "change the task on the board so the intake admits it, then run it again"
                )
        if resume_plan and self.on_resume_plan is not None:
            self.on_resume_plan(resume_plan)
        if resumed and journal is not None and self.workflow.resume.on_change == "stop" and unaccepted and not self.accept_changes:
            raise ResumeConfigChanged(
                journal.run_id, unaccepted, command=self._accept_command(only_task=only_task, wave=unit is not None)
            )
        if journal is None:
            # reserves the run directory, so a run that starts in the same minute draws another id
            journal = EventJournal(self.runs_dir / new_run_id(runs_dir=self.runs_dir))
            own(journal.run_id)

        journal.listener = self._journal_listener()
        land_ws: Workspace | None = None
        land_branch: str | None = None
        land_problem: str | None = None
        if unit is None:
            # rendered from the journaled `--base-ref`, so a resume names the same integration branch
            ref = self.base_ref if run_base is None or run_base.ref is None else run_base.ref
            land_branch = self._render_land_branch({"run": {"id": journal.run_id}, "base": {"ref": ref}})
            if land_branch is not None:
                try:
                    land_ws = self._acquire_land_branch(land_branch, base)
                    base = land_ws.branch or land_branch
                except Exception as exc:
                    if run_base is None:
                        raise
                    land_problem = f"cannot acquire integration branch '{land_branch}': {exc}"
        # a unit run continued on a removed lane: what a node it had not ended started on and wrote
        # there is gone; journaled before the lane is cut anew, so it holds for good
        if resumed and unit is not None and journal is not None and lane_is_gone(self.workspace, only_task):
            for executions in replay.executions.values():
                rec = executions[-1]
                if rec.terminal is None:
                    journal.append(
                        StartDroppedEvent(node_id=rec.node_id, task_id=rec.task_id, session_id=rec.session_id)
                    )
            replay = journal.replay_log()
        ws = (
            self.workspace.acquire(lane, base)
            if self.workspace is not None
            else Workspace(lane=lane, path=self.workflow_dir, base_name=base)
        )
        if first_start is not None and first_start.base_commit is not None:
            ws = ws.model_copy(update={"base_ref": first_start.base_commit})
        if unit is None:
            if run_base is None:
                run_base = self._resolved_base(land_ws or ws)
            ws = ws.model_copy(update={"base_name": run_base.name})
        if land_ws is not None:
            # base.* points at the integration branch worktree, never the base checkout
            ws = ws.model_copy(update={"base_dir": land_ws.path, "base_name": land_ws.branch or base})
        if unit is not None:
            # base.* of a unit run names the wave lane: it lands there, a lock on the base acts there
            ws = ws.model_copy(update={"base_dir": unit.wave_ws.path, "base_name": base})
            self._wave_by_run[journal.run_id] = unit.wave
            if unit.on_start is not None:
                unit.on_start(journal.run_id, lane)

        self._unit_by_run[journal.run_id] = (only_task, task_ids)
        split_nid = f"{unit.flow}/split" if unit is not None and split is not None else None
        if unit is not None and len(task_ids) > 1:
            self._unit_members_by_run[journal.run_id] = [task] + [self._read_task(t) for t in task_ids[1:]]
            self._unit_flows_by_run[journal.run_id] = dict(unit.task_flows)
        # the tasks whose pass the journal holds already: a resume does not start those again; the
        # split's own node belongs to no pass
        began = (
            {
                tid
                for ev in journal.read_events()
                if (tid := getattr(ev, "task_id", None)) and getattr(ev, "node_id", None) != split_nid
            }
            if resumed
            else set()
        )

        workflow_file = (
            _keep_source(
                journal.run_dir, "workflow", self.workflow_path, self.workflow_source,
                extends=self.workflow.extends_files,
            )
            if self.workflow_path is not None and self.workflow_source is not None
            else None
        )
        policy_file = (
            _keep_source(journal.run_dir, "policy", self.policy_path, self.policy_source)
            if self.policy_path is not None and self.policy_source is not None
            else None
        )
        code_commit, code_dirty = _running_code_checkout()

        def _make_run_started(current_task: Task) -> RunStartedEvent:
            return RunStartedEvent(
                run_id=journal.run_id,
                workflow=self.workflow.name,
                entry=self.workflow.entry,
                only_task=only_task,
                resumed=resumed,
                intake_filters=(
                    first_start.intake_filters
                    if first_start is not None
                    else [str(f) for f in self.intake_filters] or None
                ),
                task=_task_as_read(current_task),
                unit_tasks=task_ids if len(task_ids) > 1 else None,
                workflow_file=workflow_file,
                policy_file=policy_file,
                dopflow_version=__version__,
                dopflow_commit=code_commit,
                dopflow_dirty=code_dirty,
                route_override=self.router.route_override if self.router is not None else None,
                base_commit=ws.base_ref,
                base_name=ws.base_name,
                run_base=run_base,
                wave_run=unit.wave.id if unit is not None else None,
                wave_outputs=dict(unit.outputs) if unit is not None else None,
                worktree=ws.path.name or None,
                actor=actor,
                recorded_outputs=self.workflow.recorded_outputs or None,
            )

        if not resumed and self.tasks is not None and split is None:
            try:
                task = self._start_pass(task, journal, lane)
            except Exception as exc:
                journal.append(_make_run_started(task))
                journal.append(
                    RunCompletedEvent(
                        run_id=journal.run_id,
                        ok=False,
                        error=str(exc) or type(exc).__name__,
                    )
                )
                raise

        journal.append(_make_run_started(task))
        if not resumed:
            # a run of a moved task uses its move (`dop move`), whoever started it
            for tid in task_ids:
                spend_move(self.runs_dir, tid, run_id=journal.run_id)
        _journal_source_changes(
            journal,
            workflow_file=workflow_file,
            workflow_path=self.workflow_path,
            policy_file=policy_file,
            policy_path=self.policy_path,
        )
        if resumed and resume_changes:
            journal.append(ResumeConfigChangedEvent(run_id=journal.run_id, changes=resume_changes))
            if self.accept_changes and unaccepted:
                journal.append(
                    ResumeChangesAcceptedEvent(run_id=journal.run_id, changes=resume_changes, actor=actor)
                )
        spec = getattr(self.router, "spec", None)
        for old, new, where in getattr(spec, "deprecated_terms", []):
            journal.note_deprecated(old, new, where)

        # before the unit run's first node, a kept lane it continues on keeps the unit's work only
        lane_problem: str | None = None
        if unit is not None and not any(isinstance(e, NodeStartedEvent) for e in journal.read_events()):
            lane_problem = self._drop_foreign_commits(ws, only_task, journal)

        ok = True
        error: str | None = None
        failure: _FlowFailure | None = None
        parked: _RunParked | None = None
        task_park: TaskPark | None = None
        # a unit run lands on the wave lane, which is dopflow's own, whatever `--no-land` says
        land = self.workflow.scheduler.land if self.land or unit is not None else None
        # a unit of several tasks lands once after its last pass, or after each with `land_per: task`;
        # a pass runs one package
        land_each = unit is None or unit.land_per == "task"
        landed = False
        landed_tasks: list[str] = []
        # what this unit run lost with its removed lane: ended passes are replayed with nowhere to
        # land, and it fails at a pass under way, whose completed nodes a replay would not run again
        lost = lost_passes(self.runs_dir, journal) if unit is not None and resumed else set()
        under_way = lost_under_way(self.runs_dir, journal) if unit is not None and resumed else []
        tip: str | None = None
        residual_error = ""
        # the board writes of the passes that ended ok, and the failed writes among them
        owed: list[OwedTransition] = []
        board_failed: list[tuple[OwedTransition, str]] = []
        # the tasks of the pass that failed, exhausted a loop or parked: they get that transition
        stopped_members: list[Task] = []
        packages: list[list[str]] = [[tid] for tid in task_ids]
        run = LiveRun(
            task=task,
            ws=ws,
            journal=journal,
            replay=replay,
            fresh=not resumed,
            wave=unit.wave if unit else None,
        )
        # a run that lands into the base checkout itself checks what that checkout is on
        landing_base = run_base if land_branch is None else None
        if unit is not None:
            run.outputs.update(unit.outputs)
        outputs = run.outputs
        members = [task]
        pass_resumed = resumed
        if split is not None:
            try:
                if lane_problem is not None:
                    raise _FlowFailure(lane_problem)
                packages = await self._plan_unit(
                    run, unit=cast(UnitLink, unit), split=split, tasks=self._unit_members_by_run[journal.run_id],
                    state_before=state_before if resumed else None, began=began,
                )
            except _FlowFailure as exc:
                ok = False
                error = str(exc)
                failure = exc
                packages = []
            except _RunParked as exc:
                parked = exc
                packages = []
        for index, ids in enumerate(packages):
            last = index == len(packages) - 1
            first_unstarted = not (index == 0 and split is None)
            members = [task if index == 0 and split is None else self._read_task(ids[0])]
            members += [self._read_task(tid) for tid in ids[1:]]
            if first_unstarted and self.tasks is not None:
                # a pass starts its tasks: the first of a unit of one task, or of an unsplit unit, started before
                members = [m if m.id in began else self._start_pass(m, journal, lane) for m in members]
            task = members[0]
            pass_resumed = resumed and ((index == 0 and split is None) or any(m.id in began for m in members))
            initial_edge_counts = self._seed_task_rounds(
                task, ws, journal, pass_resumed=pass_resumed, replay=replay, mates=members[1:]
            )
            self._package_by_run[journal.run_id] = members
            run = LiveRun(
                task=task,
                ws=ws,
                journal=journal,
                replay=replay,
                fresh=not pass_resumed,
                edge_counts=initial_edge_counts,
                wave=unit.wave if unit else None,
                package=members if len(members) > 1 else [],
                landing_base=landing_base,
            )
            outputs = run.outputs
            if unit is not None:
                outputs.update(unit.outputs)
            landed = False
            flows = [self.workflow.entry if unit is None else unit.flow_of(task.id)]
            if land and (last or land_each):
                flows.append(land)
            try:
                if lane_problem is not None:
                    raise _FlowFailure(lane_problem)
                if any(m.id in under_way for m in members):
                    raise _FlowFailure(
                        f"lane '{lane}' was removed while the pass of {', '.join(under_way)} was under way, and "
                        "with it the work of its completed steps; set the task back to ready to run it again"
                    )
                if land_problem is not None:
                    raise _RunParked(land_problem)
                for flow_name in flows:
                    if flow_name == land:
                        run.landing = True
                        held_land: Any = (
                            self._land_turn(run, flow_name=flow_name) if unit is not None else contextlib.nullcontext()
                        )
                        async with held_land as run.land_hold:
                            tip = self._land_tip(run)  # what the land flow rebases and merges
                            await self._run_flow(run, flow_name=flow_name)
                        run.land_hold = None
                        # the land flow ran to its end: its merge node merged the lane
                        landed = True
                    else:
                        await self._run_flow(run, flow_name=flow_name)
            except _FlowFailure as exc:
                ok = False
                error = str(exc)
                failure = exc
                stopped_members = members
            except _RunParked as exc:
                parked = exc
            except _TaskParked as exc:
                ok = False
                task_park = exc.park
                stopped_members = members
            self._settle_loop_ends(run)
            if parked is not None or not ok or last:
                break
            # a pass that ended ok: its tasks move on before the next pass starts
            if unit is not None:
                self._journal_pass_ended(run, landed=landed)
            residual_error = self._pass_residual_note(run, journal)
            for member in members:
                item = self._owed_ok(
                    run, member, event="success", landed=landed, residual_error=residual_error, unit=unit
                )
                owed.append(item)
                if failed := self._try_owed(item, member, journal, run.outputs, fresh=not pass_resumed):
                    board_failed.append((item, f"{member.id}: {failed}"))
            if landed:
                landed_tasks.extend(m.id for m in members if m.id not in lost)
                landed_tasks.extend(self._kept_on_lane(only_task, journal, unit, task_ids, landed_tasks))
        if landed and ok:
            # the last landing carries every pass of this run, and the passes a kept lane holds
            passed_ids = [tid for ids in packages for tid in ids if tid not in lost]
            landed_tasks = [*passed_ids, *self._kept_on_lane(only_task, journal, unit, task_ids, passed_ids)]

        if parked is not None:
            # no run_completed: the run stays interrupted, no task transition applies
            if parked.account is None and self.tasks is not None and "can_comment" in self.tasks.capabilities:
                with contextlib.suppress(Exception), self._board_lock:
                    self.tasks.add_comment(
                        task.id,
                        f"dopflow run {journal.run_id} parked: {truncate_tail(str(parked), 500)}",
                    )
            return RunOutcome(
                run_id=journal.run_id,
                ok=False,
                resumed=resumed,
                parked=True,
                parked_account=parked.account,
                parked_until=parked.until,
                error=str(parked),
                events_path=journal.events_path,
                state=journal.reconstruct(),
                resume_plan=resume_plan,
                resume_changes=resume_changes,
            )

        if ok and packages:
            if unit is not None:
                self._journal_pass_ended(run, landed=landed)
            residual_error = self._pass_residual_note(run, journal)

        if ok and landed:
            self._warn_landed_dirty(run)
        # the board writes this end of the run owes, journaled with it so that a later start can make
        # up the ones a crash or a failing board leaves out
        final: list[tuple[OwedTransition, Task]] = []
        if self.tasks is not None and ok:
            ok_event = self.workflow.tasks.transitions.ok_event(landed and unit is None)
            for member in members:
                item = self._owed_ok(
                    run, member, event=ok_event, landed=landed, residual_error=residual_error, unit=unit
                )
                final.append((item, member))
        elif self.tasks is not None and failure is not None:
            event: Literal["failure", "exhausted"] = "exhausted" if failure.exhausted else "failure"
            # every task of the failed pass gets the transition; a failed plan started none
            for member in stopped_members:
                item = OwedTransition(
                    task_id=member.id,
                    event=event,
                    note=f"dopflow run {journal.run_id} {event}: {truncate_tail(error or '', 500)}",
                    reason=error or "",
                    findings=failure.findings,
                )
                final.append((item, member))
        elif self.tasks is not None and task_park is not None:
            # a park stops the whole package: every task of it waits for the person
            for member in stopped_members:
                item = OwedTransition(
                    task_id=member.id,
                    event="parked",
                    note=f"dopflow run {journal.run_id} parked ({task_park.kind}): {truncate_tail(task_park.reason, 500)}",
                    reason=task_park.reason,
                    kind=task_park.kind,
                )
                final.append((item, member))
        owed.extend(item for item, _ in final)
        for item in self._owed_left_out(journal):
            owed.append(item)
            records = [
                ev
                for ev in journal.read_events()
                if isinstance(ev, BoardTransitionEvent) and ev.task_id == item.task_id and ev.task_event == "parked"
            ]
            if records and not any(ev.ok for ev in records):
                board_failed.append((item, f"{item.task_id}: board transition parked failed: {records[-1].error}"))

        skipped = self.workflow.scheduler.land if ok and unit is None and land is None else None
        if skipped is not None and not self._land_reached_base(journal.read_events()):
            # the task did not reach the base, so this run overtakes no other one
            reason = f"--no-land: the land flow '{skipped}' is skipped"
            journal.append(LandSkippedEvent(flow=skipped, reason=reason))
        # the run's duration sums its segments: the ones before this start come from the journal
        prior_ms = sum(run_segments_ms(journal.read_events())[:-1])
        elapsed_ms = prior_ms + int((time.monotonic() - started_monotonic) * 1000)
        journal.append(
            RunCompletedEvent(
                run_id=journal.run_id,
                ok=ok,
                duration_ms=elapsed_ms,
                error=error,
                park=task_park,
                landed_tasks=landed_tasks,
                board_owed=[item for item in owed if self._configured(item)],
            )
        )
        final_state = journal.reconstruct()
        for item, member in final:
            if failed := self._try_owed(item, member, journal, outputs, fresh=not pass_resumed):
                if not ok:
                    error = f"{error}; {failed}" if error else failed
                else:
                    board_failed.append((item, f"{member.id}: {failed}"))
        board_error = "; ".join(text for _, text in board_failed) or None

        self._post_run_summary(task, journal, ws.path)
        self._notify_run_ended(
            run,
            ok=ok,
            landed=landed,
            error=error,
            status="ok" if ok else "parked" if task_park is not None else "failed",
            outputs=outputs,
            tip=tip,
        )
        self._release_lane(task, ws, journal, ok=ok, landed=landed, parked=task_park is not None)
        met_criteria = dict(final_state.met_criteria)
        if unit is not None and self.workflow.units.by != "task":
            for tid, met in carried_to_wave_lane(self.runs_dir, journal).items():
                if tid in landed_tasks and (met.ac or met.dod):
                    met_criteria.setdefault(tid, met)
        return RunOutcome(
            run_id=journal.run_id,
            ok=ok,
            resumed=resumed,
            task_park=task_park,
            error=error,
            landed=landed and ok,
            landed_tasks=landed_tasks,
            board_error=board_error,
            board_pending=self._pending_statuses([item for item, _ in board_failed]),
            met_criteria=met_criteria,
            events_path=journal.events_path,
            state=final_state,
            resume_plan=resume_plan,
            resume_changes=resume_changes,
        )

    def _pending_statuses(self, failed: list[OwedTransition]) -> dict[str, str]:
        """Per task of a failed board write, the status the write would have set."""
        pending: dict[str, str] = {}
        for item in failed:
            event: TaskEvent = item.event
            if event == "landed":
                try:
                    event = self._event_of(item, self._read_task(item.task_id))
                except Exception as exc:  # noqa: BLE001 - a board that cannot be read leaves the dependants waiting
                    logger.warning("cannot read task %s for its pending status: %s", item.task_id, exc)
                    continue
            if (transition := self.workflow.tasks.transitions.for_event(event)) is not None:
                pending[item.task_id] = transition.to
        return pending

    def _arm_of(self, unit: UnitLink, task: Task) -> str:
        """What the experiments decide for `task`: the flow its pass walks and the arm of each
        enabled experiment. Tasks of one package must agree on it."""
        arms = ""
        if self.router is not None and not self.harness_override:
            arms = ", ".join(f"{name}={arm}" for name, arm in self.router.arms_of_task(task.id))
        return f"{unit.flow_of(task.id)}" + (f" [{arms}]" if arms else "")

    def _journal_pass_ended(self, run: LiveRun, *, landed: bool) -> None:
        """Journal `pass_ended` for every task of the pass that ended ok, each with the criteria its
        own review verdicts met."""
        package = len(run.members) > 1
        for member in run.members:
            met = met_agent_criteria(member, run.outputs.get("review.criteria"), package=package)
            run.journal.append(PassEndedEvent(task_id=member.id, landed=landed, met_ac=met.ac, met_dod=met.dod))

    async def _plan_unit(
        self,
        run: LiveRun,
        *,
        unit: UnitLink,
        split: str,
        tasks: list[Task],
        state_before: RunState | None,
        began: set[str],
    ) -> list[list[str]]:
        """The packages of a unit run of several tasks, in pass order.

        A resumed unit run keeps the packages its journal recorded (`unit_planned`) and splits again
        only when it never began a pass and recorded none; one that began without a plan runs one
        package per task. Otherwise the `split` module runs once on the lane as it stands, and the
        engine checks its `unit.packages` against the unit's tasks before anything starts: a plan it
        refuses fails the unit run, and no task has started. A task the plan leaves out parks."""
        journal = run.journal
        recorded = state_before.packages if state_before is not None else None
        if recorded is None and began:
            return [[t.id] for t in tasks]
        if recorded is not None:
            assert state_before is not None
            left_out = list(state_before.left_out)
            packages = [list(p) for p in recorded]
        else:
            mod = self.workflow.modules[split]
            nid = f"{unit.flow}/split"
            ok, node_outputs, err = await self._execute_module(
                run, flow_name=unit.flow, step_id="split", module_name=split, mod=mod
            )
            if not ok:
                raise _FlowFailure(f"{nid} (the unit plan) failed: {err or 'no reason given'}")
            try:
                plan = parse_plan(node_outputs.get(PLAN_KEY))
                packages = check_plan(plan, tasks, arm_of=lambda t: self._arm_of(unit, t))
            except PlanRefused as exc:
                raise _FlowFailure(f"{nid} (the unit plan) refused: {exc}") from exc
            left_out = plan.left_out
            journal.append(UnitPlannedEvent(source="split", node_id=nid, packages=plan.packages, left_out=left_out))
        self._park_left_out(run, tasks, left_out)
        return packages

    def _park_left_out(self, run: LiveRun, tasks: list[Task], left_out: list[LeftOut]) -> None:
        """Apply `parked` to each task the plan left out, once: a resume that finds the transition
        journaled applies nothing again. A failed board write is journaled and logged, and the
        packages run on."""
        if self.tasks is None:
            return
        journal = run.journal
        done = {
            ev.task_id
            for ev in journal.read_events()
            if isinstance(ev, BoardTransitionEvent) and ev.task_event == "parked"
        }
        by_id = {t.id: t for t in tasks}
        for entry in left_out:
            if entry.task in done:
                continue
            member = by_id[entry.task]
            try:
                self._apply_task_transition(
                    "parked",
                    member,
                    self._context(member, fresh=True, outputs={}, journal=journal),
                    journal=journal,
                    note=f"dopflow run {journal.run_id} left it out of the unit's packages ({entry.kind}): "
                    f"{truncate_tail(entry.reason, 500)}",
                    reason=entry.reason,
                    kind=entry.kind,
                )
            except Exception as exc:  # noqa: BLE001 - the unit's other packages must not wait for a board write
                logger.warning("task %s: the parked transition of its left-out failed: %s", member.id, exc)

    def _kept_on_lane(
        self, unit_id: str, journal: EventJournal, unit: UnitLink | None, task_ids: list[str], known: list[str]
    ) -> list[str]:
        """The tasks of earlier unit runs of the unit `unit_id` whose change a landing of this run
        carries and `known` does not name yet: those on the kept lane, and those an earlier landing
        of this run took to the wave lane, which it holds though the unit lane was removed since."""
        if unit is None or self.workflow.units.by == "task":  # a unit of one task keeps no mates
            return []
        kept = kept_lane_tasks(self.runs_dir, exclude_run=journal.run_id).get(unit_id, [])
        carried = carried_to_wave_lane(self.runs_dir, journal)
        return [t for t in dict.fromkeys([*kept, *carried]) if t not in known and t not in task_ids]

    def _read_task(self, task_id: str) -> Task:
        """The task `task_id` as the board holds it now; a stand-in without a board."""
        return self.tasks.get_task(task_id) if self.tasks is not None else Task(id=task_id, title=task_id)

    def _seed_task_rounds(
        self,
        task: Task,
        ws: Workspace,
        journal: EventJournal,
        *,
        pass_resumed: bool,
        replay: ReplayLog,
        mates: Sequence[Task] = (),
    ) -> dict[str, int]:
        """Edge round counts for `task` at the start of its pass.

        A resumed pass restores the carried-over counts its own journal recorded (`rounds_carried`).
        A fresh pass consumes any pending `dop reset`, else (under `rounds.across_runs: keep`) reads
        only the task's latest earlier run (`task.runs[-1]`) to carry its cumulative `edge_counts`
        forward; if that earlier run's commit is no longer in the lane, it journals `work_discarded`
        and starts from 0 (so the next edge taken counts as 1). Records `journal.run_id` on the task
        through the task provider.

        A package of several tasks holds its rounds under its lead `task`. A `dop reset` of any of its
        `mates` starts the package's rounds again, and the run is recorded on every one of them.
        """
        prefix = f"{task.id}::"
        if pass_resumed:
            return {k: v for k, v in replay.initial_edge_counts.items() if k.startswith(prefix)}

        prior_runs = [r for r in task.runs if r != journal.run_id]
        latest_prior = prior_runs[-1] if prior_runs else None
        resets = [spend_reset(self.runs_dir, m.id, run_id=journal.run_id) for m in (task, *mates)]
        pending_reset = next((r for r in resets if r is not None), None)
        initial_counts: dict[str, int] = {}

        if self.workflow.rounds.across_runs == "reset" or pending_reset is not None:
            if pending_reset is not None:
                journal.append(
                    RoundsResetEvent(
                        task_id=task.id,
                        from_run=latest_prior,
                        reason=pending_reset.reason,
                        actor=pending_reset.actor,
                    )
                )
        elif latest_prior is not None:
            prev_journal = EventJournal(self.runs_dir / latest_prior)
            if prev_journal.events_path.is_file():
                prev_events = prev_journal.read_events()
                prev_state = reconstruct_state(prev_events)
                prev_counts = {
                    k: v for k, v in prev_state.edge_counts.items() if k.startswith(prefix) and v > 0
                }
                prev_commit = _latest_task_commit(prev_events, task.id)
                contains = getattr(self.workspace, "contains", None)
                if prev_commit is not None and self._replayed_commit(ws, journal, prev_commit):
                    prev_commit = self._head_of(ws)  # the lane holds its change on a new commit
                if prev_commit is not None and contains is not None and not contains(ws, prev_commit):
                    journal.append(
                        WorkDiscardedEvent(
                            task_id=task.id,
                            discarded_run=latest_prior,
                            commit=prev_commit,
                            prior_edge_counts=prev_counts,
                        )
                    )
                elif prev_counts:
                    initial_counts = dict(prev_counts)
                    journal.append(
                        RoundsCarriedEvent(
                            task_id=task.id,
                            from_run=latest_prior,
                            edge_counts=prev_counts,
                            commit=prev_commit,
                        )
                    )
            else:
                journal.append(
                    WorkDiscardedEvent(
                        task_id=task.id,
                        discarded_run=latest_prior,
                        reason="journal_missing",
                    )
                )

        record_run = getattr(self.tasks, "record_run", None) if self.tasks is not None else None
        if record_run is not None:
            for member in (task, *mates):
                with contextlib.suppress(Exception), self._board_lock:
                    record_run(member.id, journal.run_id)
        return initial_counts

    def _start_pass(self, task: Task, journal: EventJournal, lane: str) -> Task:
        """Apply `start` to `task` as its pass begins, and read it again."""
        assert self.tasks is not None
        ctx = self._context(task, fresh=True, outputs={}, journal=journal)
        self._apply_task_transition(
            "start", task, ctx, journal=journal, note=f"dopflow run {journal.run_id} started", owner=lane
        )
        return self.tasks.get_task(task.id)

    def _pass_residual_note(self, run: LiveRun, journal: EventJournal) -> str:
        """Post the residual findings note of a pass that ended ok, under its lead task (the node
        keys of a package are the lead's); the error text when it fails."""
        if self.tasks is None:
            return ""
        try:
            self._post_residual_note(run.task, journal)
        except Exception as exc:  # noqa: BLE001 - best effort: the board write must not undo an ok run
            return f"; posting the residual findings note failed: {exc}"
        return ""

    async def _run_switch(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> None:
        """Select and run the case flow for `step.by`, journaling `switch_taken` before its first
        node; on resume, continue in the journaled target flow."""
        assert step.by is not None and step.cases is not None
        nid = f"{flow_name}/{step.step_id}"
        nkey = node_key(nid, run.task.id)
        prior = run.next_switch(nkey)
        if prior is not None:
            target = prior.target
        else:
            if step.by in self._unproduced(run.outputs) or step.by not in run.outputs:
                raise _FlowFailure(
                    f"flow '{flow_name}' step '{step.step_id}' switch by reads '{step.by}', "
                    "which no node has produced"
                )
            value = str(run.outputs[step.by])
            target = step.cases.get(value) or step.default or ""
            if not target:
                raise _FlowFailure(
                    f"flow '{flow_name}' step '{step.step_id}' switch on '{step.by}': "
                    f"no case or default for value {value!r}"
                )
            run.journal.append(
                SwitchTakenEvent(
                    node_id=nid,
                    task_id=run.task.id,
                    flow=flow_name,
                    step_id=step.step_id,
                    by=step.by,
                    value=value,
                    target=target,
                )
            )
        await self._run_flow(run, flow_name=target)

    def _step_runs(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> bool:
        """Whether this pass of the walk runs `step`: it has no `when:`, or its `when:` holds. A step
        whose latest attempt failed runs whatever its `when:` says, and so does a pass the journal
        holds an unfinished execution, one with findings, or a switch, of."""
        if step.when is None:
            return True
        nid = f"{flow_name}/{step.step_id}"
        nkey = node_key(nid, run.task.id)
        ran = nkey in run.unpassed
        for node, module in step.step_nodes().items():
            rec = run.pending_execution(node_key(f"{flow_name}/{node}", run.task.id))
            if rec is None:
                continue
            mod = self.workflow.modules.get(module)
            ran = ran or rec.terminal != "completed" or bool(rec.outputs.get(_findings_key(mod)))
        ran = ran or (step.type == "switch" and run.holds_switch(nkey))
        ctx = self._context(run.task, fresh=run.fresh, outputs=run.outputs, journal=run.journal, ws=run.ws)
        return self._decide_when(
            run,
            expr=step.when,
            ctx=ctx,
            flow_name=flow_name,
            step=step,
            edge=None,
            forced=ran,
        )

    def _edge_holds(
        self,
        run: LiveRun,
        *,
        edge: EdgeSpec,
        edge_kind: Literal["on_fail", "on_findings"],
        flow_name: str,
        step: StepSpec,
        ctx: dict[str, Any],
        cause: str | None = None,
    ) -> bool:
        """Whether the `when:` of `edge` lets the walk take it; an edge the journal holds a further
        taking of is taken."""
        if edge.when is None:
            return True
        ck = f"{node_key(f'{flow_name}/{step.step_id}', run.task.id)}:{edge_kind}"
        return self._decide_when(
            run,
            expr=edge.when,
            ctx=ctx,
            flow_name=flow_name,
            step=step,
            edge=edge_kind,
            forced=run.replay.edge_counts.get(ck, 0) > run.edge_counts.get(ck, 0),
            cause=cause,
        )

    def _decide_when(
        self,
        run: LiveRun,
        *,
        expr: str,
        ctx: dict[str, Any],
        flow_name: str,
        step: StepSpec,
        edge: Literal["on_fail", "on_findings"] | None,
        forced: bool,
        cause: str | None = None,
    ) -> bool:
        """One decision of a `when:`: the journaled one for this pass, else `expr` evaluated (or True
        when `forced`) and journaled, so a resume takes the same branch whatever the state is then."""
        nid = f"{flow_name}/{step.step_id}"
        recorded = run.next_when(nid, edge)
        if recorded is not None:
            return recorded.holds
        what = "when" if edge is None else f"edge {edge}.when"
        holds = forced or self._holds(
            expr, ctx, run.outputs, f"flow '{flow_name}' step '{step.step_id}' {what}", cause=cause
        )
        run.journal.append(
            WhenEvaluatedEvent(
                node_id=nid,
                task_id=run.task.id,
                flow=flow_name,
                step_id=step.step_id,
                edge=edge,
                when=expr,
                holds=holds,
                forced=forced,
            )
        )
        return holds

    async def _run_flow(self, run: LiveRun, *, flow_name: str) -> None:
        task, outputs = run.task, run.outputs
        steps = self.workflow.flows[flow_name]
        index_by_id = {s.step_id: i for i, s in enumerate(steps)}
        pending_then_target: tuple[str, str] | None = None  # (goto_step_id, then_target)
        idx = 0

        while idx < len(steps):
            step = steps[idx]
            if not self._step_runs(run, flow_name=flow_name, step=step):
                idx += 1
                continue

            if step.type == "subflow":
                assert step.run is not None
                await self._run_flow(run, flow_name=step.run)
                idx += 1
                continue

            if step.type == "switch":
                await self._run_switch(run, flow_name=flow_name, step=step)
                idx += 1
                continue

            if step.type == "parallel":
                await self._run_parallel(run, flow_name=flow_name, step=step)
                idx += 1
                continue

            if step.type == "file-tasks":
                await self._file_tasks(run, flow_name=flow_name, step=step)
                idx += 1
                continue

            if step.type == "pool":
                await self._run_pool(run, flow_name=flow_name, step=step)
                idx += 1
                continue

            assert step.use is not None
            mod = self.workflow.modules[step.use]
            nid = f"{flow_name}/{step.step_id}"
            nkey = node_key(nid, task.id)

            succeeded, node_outputs, err_msg = await self._execute_module(
                run,
                flow_name=flow_name,
                step_id=step.step_id,
                module_name=step.use,
                mod=mod,
                lock=step.lock,
            )
            for k in _FAILURE_KEYS:  # the failure is only offered to the node entered through on_fail
                outputs.pop(k, None)
            _raise_if_parked(node_outputs, nid)
            ctx = self._context(task, fresh=run.fresh, outputs=outputs, journal=run.journal, ws=run.ws)

            # Check `on_fail`
            if not succeeded:
                run.unpassed.add(nkey)
                edge = step.on_fail
                if edge is None or not self._edge_holds(
                    run,
                    edge=edge,
                    edge_kind="on_fail",
                    flow_name=flow_name,
                    step=step,
                    ctx=ctx,
                    cause=f"node {nid} failed: {err_msg}" if err_msg else f"node {nid} failed",
                ):
                    raise _FlowFailure(err_msg or f"node {nid} failed")
                next_idx = await self._take_edge(
                    run,
                    edge_kind="on_fail",
                    edge=edge,
                    flow_name=flow_name,
                    step=step,
                    nid=nid,
                    nkey=nkey,
                    cur_idx=idx,
                    index_by_id=index_by_id,
                    failure_msg=err_msg or f"node {nid} failed",
                )
                if edge.goto and edge.then:
                    pending_then_target = (edge.goto, edge.then)
                idx = next_idx
                continue

            run.unpassed.discard(nkey)

            # Check `on_findings`
            findings_key = _findings_key(self.workflow.modules.get(step.use or ""))
            findings = node_outputs.get(findings_key)
            run.walk_ends.pop(nkey, None)  # an earlier attempt's decision is no longer the node's last
            if findings == [] and step.on_findings is not None:
                run.walk_ends[nkey] = self._loop_end(
                    run, flow_name=flow_name, step=step, nid=nid, attempt=run.cursors.get(nkey, 1),
                    reason="no_blocking", outcome="pass", findings=[],
                )
            if isinstance(findings, list) and findings and step.on_findings is not None:
                edge = step.on_findings
                if self._edge_holds(
                    run, edge=edge, edge_kind="on_findings", flow_name=flow_name, step=step, ctx=ctx
                ) and self._findings_loop_goes_on(
                    run,
                    edge=edge,
                    findings=findings,
                    findings_key=findings_key,
                    flow_name=flow_name,
                    step=step,
                    nid=nid,
                    nkey=nkey,
                    attempt=run.cursors.get(nkey, 1),
                ):
                    next_idx = await self._take_edge(
                        run,
                        edge_kind="on_findings",
                        edge=edge,
                        flow_name=flow_name,
                        step=step,
                        nid=nid,
                        nkey=nkey,
                        cur_idx=idx,
                        index_by_id=index_by_id,
                        failure_msg=f"node {nid} still has findings after max={edge.max} retries",
                        findings_key=findings_key,
                    )
                    if edge.goto and edge.then:
                        pending_then_target = (edge.goto, edge.then)
                    idx = next_idx
                    continue

            # Honor `goto … then: <step_or_module>` once the goto target finishes
            if pending_then_target is not None and pending_then_target[0] == step.step_id:
                _, then_target = pending_then_target
                pending_then_target = None
                if then_target in index_by_id:
                    idx = index_by_id[then_target]
                    continue
                if then_target in self.workflow.modules:
                    ok_then, then_out, then_err = await self._execute_module(
                        run,
                        flow_name=flow_name,
                        step_id=then_target,
                        module_name=then_target,
                        mod=self.workflow.modules[then_target],
                    )
                    _raise_if_parked(then_out, f"{flow_name}/{then_target}")
                    if not ok_then:
                        raise _FlowFailure(then_err or f"then module {then_target} failed")

            idx += 1
