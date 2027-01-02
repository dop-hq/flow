"""The wave run (ADR-0005): `dop run` on a workflow whose entry flow reaches a pool step.

One wave run walks the entry flow and the land flow on a wave lane cut from the base. Its steps see
`wave.id` and `wave.units`, never a task. A pool step starts one unit run per unit, at most its
`concurrency` at once (capped by the accounts' combined `max_concurrent`), each through
`StepEngine.run` with its own journal and a unit lane cut from the wave lane's head; a unit run
that ends ok has landed on the wave lane through `scheduler.land`. A unit that fails or parks its
task does not land and leaves its siblings running; the pool ends ok and delivers `<pool id>.landed`
and `<pool id>.not_landed`. A wave run in which no unit landed runs no land flow and ends ok without
landing. When the wave lands on its base, every task whose unit landed gets
`landed`; when the wave fails after that, they get `failure`.

A unit of several tasks (`units.by: parent` or `label`) runs the pool's flow once per task on its
unit lane, in dependency order: `task.*` is the pass's task, `unit.*` the whole unit. The pool's
`land_per` lands the unit once after its last task (`unit`, the default) or after each task (`task`).
A task whose pass fails or parks stops the unit: later tasks do not start, the unit does not land,
and its lane stays for a later unit run of the unit.

A unit run that parks on an account limit is resumable: while the account's reset lies within
`policy.wait_for_reset_up_to_min`, the pool waits for it and then continues the unit run with its
sessions, and units on other accounts go on meanwhile. A reset beyond that wait holds the unit: the
pool starts no further unit, and once no unit run runs, the wave run parks, interrupted, unless the
reset has come within the wait by then.

A unit run that parks without an account limit (an `exec` module's `park_on_exit`) waits for a
person: the pool sets it aside and goes on starting units, and the wave run parks, interrupted, once
nothing else can run. A resume continues it after the pool's other units.

A wave run resumes from its journal. `dop run` and `dop resume` continue the interrupted wave run of
the runs directory before they start a new one, and `dop resume` also continues a failed one of the
workflow, whose failed node runs again once a person repaired the wave lane. The wave's steps replay
from the journal as any run's do. A pool that had started reads its units from the journal and
evaluates its `items:` again only if it had not, and one with `intake: live` goes on taking in what
the intake admits: a unit run that ended is skipped and read from its
journal, a closed one counts as not landed and the task it stopped at gets `failure`, while the tasks
its landings brought to the wave lane land with the wave, an interrupted one continues
with its sessions, and a unit that had not started starts. A unit that other runs completed since it
started is left out instead, also when its unit run is closed.

While a wave runs, `<runs-dir>/scheduler.json` names it and its unit runs; `dop status` reads it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from dopflow import __version__
from dopflow.choices import PoolIntake, PoolOrder
from dopflow.engine.edges import _FAILURE_KEYS, truncate_tail
from dopflow.engine.errors import (
    IntakeRefused,
    ResumeConfigChanged,
    _FlowFailure,
    _RunParked,
    _TaskParked,
)
from dopflow.engine.host import EngineHost
from dopflow.engine.plan import ResumePlanItem, _describe_resume_plan
from dopflow.engine.resume_config import unaccepted_changes
from dopflow.engine.run_files import _journal_source_changes, _keep_source, _running_code_checkout
from dopflow.engine.run_state import LiveRun, UnitLink, WaveInfo
from dopflow.journal import (
    STATE_FILE,
    ConfigChange,
    EventJournal,
    JournalEvent,
    KeptLaneGoneEvent,
    KeptOut,
    LandSkippedEvent,
    MetCriteria,
    OwedTransition,
    PoolEndedEvent,
    PoolIntakeEvent,
    PoolOrderEvent,
    PoolPass,
    PoolStartedEvent,
    PoolStoppingEvent,
    PoolUnitAddedEvent,
    PoolUnitDroppedEvent,
    PoolUnitMovedEvent,
    ResumeChangesAcceptedEvent,
    ResumeConfigChangedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    RunState,
    UnitFinish,
    UnitRunEndedEvent,
    UnitRunParkedEvent,
    UnitRunStartedEvent,
    WaveUpdatedEvent,
    carried_to_wave_lane,
    existing_lane_tasks,
    extends_run_file,
    finished_note,
    kept_lane_tasks,
    landed_on_wave_lane,
    landed_passes,
    lane_is_gone,
    list_run_journals,
    lost_under_way,
    new_run_id,
    open_unit_runs,
    pass_under_way,
    pool_passes,
    read_state,
    run_of_workflow,
    run_segments_ms,
    scheduler_alive,
    unit_finish,
    unit_run_finish,
    utc_now_iso,
)
from dopflow.moves import moves_stamp, open_moves, spend_move, stale_moves
from dopflow.ownership import OwnedElsewhere, Ownership, run_lock, runs_dir_lock
from dopflow.processes import process_identity
from dopflow.prompt_files import frozen_prompts, snapshot_prompts
from dopflow.protocols import RouteRequest, Task, Workspace
from dopflow.routing import accounts_cap
from dopflow.rules import (
    Unit,
    in_dependency_order,
    is_done,
    parse_intake_filters,
    pool_start_order,
    select_tasks,
)
from dopflow.schema import StepSpec, load_policy
from dopflow.stops import stop_requested
from dopflow.validation import all_prompt_texts, validate_policy
from dopflow.wave_commands import (
    POOL_COMMANDS,
    WaveAddCommand,
    WaveCommand,
    WaveDropCommand,
    WaveMoveCommand,
    WaveRefreshCommand,
    WaveUpdateCommand,
    WaveUpdateDone,
    append_wave_update,
    mark_wave_command_done,
    open_wave_commands,
    open_wave_updates,
    stopped_task,
    units_to_load,
    units_to_take_back,
)

if TYPE_CHECKING:
    from dopflow.engine.core import RunOutcome

log = logging.getLogger(__name__)

WAVE_UNITS = "wave.units"
"""The `items:` of a pool that runs the wave's own units."""

_COMMAND_TRIES = 5
"""How often a pool tries a wave command that raises before it rejects it."""

_PoolWaitHook = Callable[
    [dict[asyncio.Task["UnitEnd"], str], float],
    Awaitable[list[asyncio.Task["UnitEnd"]]],
]
_pool_wait_hook: ContextVar[_PoolWaitHook | None] = ContextVar("dopflow_pool_wait_hook", default=None)


class WaveRefused(RuntimeError):
    """A wave cannot start or continue: the workflow asks for what a wave run does not support, a
    wave run waits in the runs directory that this workflow cannot continue or that a person must
    resume or close first, or another scheduler or wave runs there."""


class NoWaveToResume(Exception):
    """`dop resume` finds no interrupted wave run, and no failed one of the workflow, to continue."""


class EmptyWave(Exception):
    """The intake admits no task, so no wave starts."""


class UnitEnd(BaseModel):
    """How one unit of a pool ended; `status` as `UnitRunEndedEvent` names it, or `interrupted`
    for a unit run parked on an account limit that its pool holds when the wave run parks."""

    unit_id: str
    pool: str
    flow: str | None = None  # the flow the unit run walks
    run_id: str | None = None
    landed: bool
    status: str
    error: str | None = None
    board_error: str | None = None  # board writes of the unit run that failed, apart from how it ended
    parked_account: str | None = None  # status `interrupted`: the account the unit run waits for
    parked_until: int | None = None  # when that account frees up, epoch seconds
    landed_tasks: list[str] = Field(default_factory=list)  # the unit's tasks that reached the wave lane
    met_criteria: dict[str, MetCriteria] = Field(default_factory=dict)  # per task, met agent criteria from its pass


class WaveOutcome(BaseModel):
    """The end of a wave run. `landed` is true when the wave landed on its base; `units` lists each
    unit of each pool as it ended."""

    run_id: str
    ok: bool
    landed: bool = False
    parked: bool = False  # the wave run ended interrupted on an account limit
    parked_account: str | None = None
    parked_until: int | None = None
    error: str | None = None
    board_error: str | None = None  # the wave's own board writes that failed, apart from how it ended
    land_skipped: str | None = None  # why the wave ran no land flow
    units: list[UnitEnd] = Field(default_factory=list)
    events_path: Path
    state: RunState


def _unit_tasks_map(units: list[Unit]) -> dict[str, list[str]]:
    """The tasks of each unit that is not its own one task, as the journal records them."""
    return {u.id: list(u.tasks) for u in units if u.tasks != [u.id]}


def _ended_landed_tasks(ev: UnitRunEndedEvent, unit_tasks: list[str]) -> list[str]:
    """The tasks of a unit that reached the wave lane according to its `unit_run_ended`: the ones it
    names, else all of them for a unit that landed (a journal that predates `landed_tasks`)."""
    return list(ev.landed_tasks) or (list(unit_tasks) if ev.landed else [])


def wave_lane(run_id: str) -> str:
    """The lane of the wave run `run_id`."""
    return f"wave-{run_id}"


def interrupted_waves(runs_dir: Path) -> list[EventJournal]:
    """Wave runs in `runs_dir` that started and neither ended nor were closed, oldest first; a wave
    that a live process runs (`scheduler.json`) is running, not interrupted."""
    sched = read_state(runs_dir)
    live = sched.get("wave") if sched is not None and scheduler_alive(sched) else None
    return [
        journal
        for journal in list_run_journals(runs_dir)
        if journal.run_id != live
        and (state := journal.reconstruct()).wave_units is not None
        and state.status == "interrupted"
    ]


def failed_waves(runs_dir: Path) -> list[EventJournal]:
    """Wave runs in `runs_dir` that ended failed and were neither resumed to a landing nor closed,
    oldest first."""
    return [
        journal
        for journal in list_run_journals(runs_dir)
        if (state := journal.reconstruct()).wave_units is not None and state.status == "failed"
    ]


def _close_advice(unit_run: str) -> str:
    """How the error of a unit the wave left out ends while its unit run `unit_run` is open."""
    return f"; close it with dop close {unit_run}"


def _open_units_note(runs_dir: Path, wave_run: str) -> str:
    """The open unit runs `dop close` closes with the wave run `wave_run`, as a sentence part."""
    units = open_unit_runs(runs_dir, wave_run)
    if not units:
        return ""
    named = ", ".join(f"{j.run_id} ({state.only_task})" for j, state in units)
    return (
        f"; that closes its open unit runs {named} as well, and their tasks keep the board status "
        "their start gave them, so the intake takes them into a later wave once you set them back"
    )


def _owner_of(journal: EventJournal) -> tuple[str, str]:
    """The workflow that started the wave run of `journal`, and what alone continues the run: that
    workflow, or for a run of a workflow with `extends` the file it started from."""
    named = f"workflow '{journal.reconstruct().workflow}'"
    path = extends_run_file(journal.read_events())
    return (named, "that workflow") if path is None else (f"{named} from {path}", "that file")


def interrupted_wave_message(runs_dir: Path, journal: EventJournal) -> str:
    """Why this workflow cannot continue the interrupted wave run of `journal`: another workflow
    started it. Names `dop close`, the open unit runs it closes too, and their tasks' board status."""
    started_by, owner = _owner_of(journal)
    return (
        f"wave run {journal.run_id} of {started_by} is interrupted, and only {owner} "
        f"continues it; close it with dop close {journal.run_id} to start a new wave"
        + _open_units_note(runs_dir, journal.run_id)
    )


def renamed_wave_message(runs_dir: Path, journal: EventJournal, *, workflow: str) -> str:
    """Why `dop run` starts no wave beside the interrupted wave run of `journal`, which this
    workflow file started before it was renamed to `workflow`: `dop resume` continues it."""
    return (
        f"wave run {journal.run_id} of this workflow file is interrupted and started as workflow "
        f"'{journal.reconstruct().workflow}', not '{workflow}'; continue it with dop resume, or close it "
        f"with dop close {journal.run_id} to start a new wave" + _open_units_note(runs_dir, journal.run_id)
    )


def failed_wave_message(runs_dir: Path, journal: EventJournal, *, foreign: bool = False) -> str:
    """Why no wave starts while the wave run of `journal` is failed: repair its wave lane and
    continue it with `dop resume`, or close it with `dop close`. A `foreign` one, which another
    workflow started, only that workflow continues, so the message names `dop close`."""
    if foreign:
        started_by, owner = _owner_of(journal)
        return (
            f"wave run {journal.run_id} of {started_by} failed and is neither landed nor closed, "
            f"and only {owner} continues it; close it with dop close {journal.run_id} to start a new wave"
            + _open_units_note(runs_dir, journal.run_id)
        )
    return (
        f"wave run {journal.run_id} failed and is neither landed nor closed; repair its wave lane and "
        f"continue it with dop resume, or close it with dop close {journal.run_id} to start a new wave"
        + _open_units_note(runs_dir, journal.run_id)
    )


class _WaveStateFile:
    """`<runs-dir>/scheduler.json` while a wave runs: the wave run and its unit runs, in the shape
    the scheduler writes, so `dop status`, `dop tail` and `dop close` see them."""

    def __init__(self, engine: WaveMixin, run_id: str) -> None:
        self.engine = engine
        self.run_id = run_id
        self.path = engine.runs_dir / STATE_FILE
        self.started_at = utc_now_iso()
        self.lanes = 1
        self.units: dict[str, dict[str, Any]] = {}
        self.stopped = False
        self._lock = threading.Lock()

    def refuse_if_taken(self) -> None:
        other = read_state(self.engine.runs_dir)
        if other is not None and other.get("pid") != os.getpid() and scheduler_alive(other):
            raise WaveRefused(f"another scheduler (pid {other.get('pid')}) is running on {self.engine.runs_dir}")

    def stopping(self) -> bool:
        """Whether an operator asked this wave to start no further unit (`dop stop`)."""
        return stop_requested(self.engine.runs_dir, pid=os.getpid(), started_at=self.started_at)

    def refresh(self) -> None:
        """Write what changed since the last write, from the quota windows already known: called
        after each journal event, so it starts no probe. A stopped wave's file stays as it is, and a
        write that fails leaves the run alone."""
        if self.stopped:
            return
        try:
            self.write(probe=False)
        except Exception as exc:  # noqa: BLE001 - the file only informs; it never fails a run
            log.warning("cannot write %s: %s", self.path, exc)

    async def keep_current(self, interval_s: float) -> None:
        """Every `interval_s` seconds until cancelled, read the quota windows off the event loop
        and write the file: a session reports its window and a reset passes without an event."""
        while True:
            await asyncio.sleep(interval_s)
            if self.engine.router is not None:
                await self.engine.router.refresh_windows()
            self.refresh()

    def write(self, *, stop_reason: str | None = None, stopped: bool = False, probe: bool = True) -> None:
        self.stopped = stopped
        router = self.engine.router
        ws_repo = getattr(self.engine.workspace, "repo", None)
        payload = {
            "pid": os.getpid(),
            "process": process_identity(os.getpid()),
            "workflow": self.engine.workflow.name,
            "wave": self.run_id,
            "repo": str(Path(ws_repo).resolve()) if ws_repo is not None else None,
            "started_at": self.started_at,
            "updated_at": utc_now_iso(),
            "stopped_at": utc_now_iso() if stopped else None,
            "stop_reason": stop_reason if stopped else None,
            "lanes": self.lanes,
            "land": self.engine.workflow.scheduler.land if self.engine.land else None,
            "units": self.units,
            "soft_stop": True,
            "stopping": not stopped and self.stopping(),
            "wave_commands": list(POOL_COMMANDS),
            "waiting": [],
            "accounts": [a.model_dump() for a in router.account_statuses(probe=probe)] if router is not None else [],
        }
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)


def _titles(tasks: Iterable[Task]) -> dict[str, str]:
    """The title of each task by its id; a task whose title is its id is left out."""
    return {t.id: t.title for t in tasks if t.title and t.title != t.id}


def _dedup_changes(changes: list[ConfigChange]) -> list[ConfigChange]:
    """Deduplicate configuration changes by `(item, old, new)` while preserving order."""
    seen: set[tuple[str, str | None, str | None]] = set()
    out: list[ConfigChange] = []
    for change in changes:
        key = (change.item, change.old, change.new)
        if key not in seen:
            seen.add(key)
            out.append(change)
    return out


class WaveMixin(EngineHost):
    """The wave run of a `StepEngine` and its pool steps.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    if TYPE_CHECKING:
        runs_dir: Path
        land: bool
        workflow_path: Path | None
        workflow_source: bytes | None
        policy_path: Path | None
        policy_source: bytes | None
        on_journal_event: Any
        on_resume_plan: Any
        _wave_state: _WaveStateFile | None
        wave_state_refresh_s: float
        _wave_units_ended: list[UnitEnd]
        _wave_owed_closed: list[OwedTransition]
        wave_poll_s: float
        intake_poll_s: float
        _wave_only: bool

    def _journal_listener(self) -> Callable[[JournalEvent], None]:
        """What each journal of this engine's runs reports its events to: `on_journal_event`, and
        the state file of the wave this engine runs, which follows node starts and ends."""
        outer = self.on_journal_event

        def listen(ev: JournalEvent) -> None:
            if outer is not None:
                outer(ev)
            if self._wave_state is not None:
                self._wave_state.refresh()

        return listen

    # -------------------------------------------------------------- start

    def _snapshot_wave_prompts(self) -> dict[Path, str]:
        modules = self.workflow.modules.values()
        refs = [ref for mod in modules for ref in (mod.prompt, mod.resume_prompt) if ref]
        return snapshot_prompts(refs, self.workflow.prompt_dirs(self.workflow_dir))

    async def _serve_updates(self, journal: EventJournal, held: dict[Path, str]) -> None:
        """Apply each `dop wave update` of this wave run until cancelled."""
        while True:
            try:
                for command in open_wave_updates(journal.run_dir):
                    self._apply_update(command, journal, held)
            except Exception as exc:  # noqa: BLE001 - an unreadable command never fails the run
                log.warning("cannot serve wave updates of %s: %s", journal.run_id, exc)
            await asyncio.sleep(self.wave_poll_s)

    def _apply_update(self, command: WaveUpdateCommand, journal: EventJournal, held: dict[Path, str]) -> None:
        """Take what `command` asks for, all of it or nothing, and answer it."""
        changes: list[str] = []
        try:
            if command.policy:
                if self.router is None or self.policy_path is None:
                    raise ValueError("this wave routes by no policy file")
                source = self.policy_path.read_bytes()
                spec = load_policy(self.policy_path)
                if errors := validate_policy(self.workflow, spec).errors:
                    raise ValueError("; ".join(errors))
                changes += self.router.update_policy(spec)
                self.policy_source = spec.source or source
            if command.prompts:
                now = self._snapshot_wave_prompts()
                for file in sorted(held.keys() | now.keys()):
                    if held.get(file) != now.get(file):
                        how = "added" if file not in held else "removed" if file not in now else "changed"
                        changes.append(f"prompt {file}: {how}")
                held.clear()
                held.update(now)
        except Exception as exc:  # noqa: BLE001 - the command reports why; the wave goes on as it was
            append_wave_update(journal.run_dir, WaveUpdateDone(id=command.id, reason=str(exc)))
            return
        journal.append(WaveUpdatedEvent(policy=command.policy, prompts=command.prompts, changes=changes))
        append_wave_update(journal.run_dir, WaveUpdateDone(id=command.id, changes=changes))

    def refuse_wave(self) -> None:
        """Raise `WaveRefused` when this workflow's wave cannot start in the runs directory."""
        prompts = all_prompt_texts(self.workflow, self.workflow_dir)
        problems = self.workflow.wave_read_problems(prompts)
        if problems:
            raise WaveRefused(f"{problems[0]} (dop validate lists every such read)")

    def _owns(self, journal: EventJournal) -> bool:
        """Whether the wave run of `journal` is one of this workflow, whatever name its file had when
        it started (`run_of_workflow`)."""
        return run_of_workflow(
            journal, journal.reconstruct(), workflow=self.workflow.name, path=self.workflow_path, any_name=True
        )

    def wave_to_continue(self, *, resume: bool) -> EventJournal | None:
        """The wave run `run_wave` continues instead of starting a wave, or None to start one.

        The interrupted wave run of the runs directory comes first. A failed one blocks a new wave;
        only `resume` continues it, and only one of this workflow (the latest). Without `resume`,
        a wave run this workflow file started under another name is not continued either. Raises
        `WaveRefused` for a wave run that blocks a new wave and that this call does not continue,
        including a failed one of another workflow that `resume` finds no wave run of its own
        beside."""
        waiting = interrupted_waves(self.runs_dir)
        if waiting:
            if not self._owns(waiting[-1]):
                raise WaveRefused(interrupted_wave_message(self.runs_dir, waiting[-1]))
            if not resume and waiting[-1].reconstruct().workflow != self.workflow.name:
                raise WaveRefused(renamed_wave_message(self.runs_dir, waiting[-1], workflow=self.workflow.name))
            return waiting[-1]
        failed = failed_waves(self.runs_dir)
        if not failed:
            return None
        if resume:
            ours = [j for j in failed if self._owns(j)]
            if ours:
                return ours[-1]
        raise WaveRefused(failed_wave_message(self.runs_dir, failed[-1], foreign=not self._owns(failed[-1])))

    def wave_units(self, only_task: str | None = None) -> list[Unit]:
        """The units of a wave that starts now: the unit holding `only_task`, which the intake must
        admit, else every unit the intake admits, in board order; each unit's tasks in dependency
        order."""
        if self.tasks is None:
            if only_task is None:
                raise WaveRefused("a wave reads its units from a task board; pass --tasks or --only")
            return self.rules.units([Task(id=only_task, title=only_task)])
        if only_task is not None:
            task = self.tasks.get_task(only_task)
            if (reason := self.rules.intake(task)) is not None:
                raise IntakeRefused(
                    f"{task.id} not admitted by intake: {reason}; "
                    "change the task on the board so the intake admits it, then run it again"
                )
        admitted, _ = select_tasks(self.tasks.list_tasks(), self.rules)
        units = self.rules.units(admitted)
        if only_task is not None:
            units = [u for u in units if only_task in u.tasks]
        by_id = {t.id: t for t in admitted}
        try:
            return [Unit(id=u.id, tasks=[t.id for t in in_dependency_order([by_id[i] for i in u.tasks])]) for u in units]
        except ValueError as exc:
            raise WaveRefused(f"a unit cannot run its tasks in order: {exc}") from exc

    def _open_pool_unit_changes(
        self, wave_events: list[JournalEvent]
    ) -> tuple[list[ConfigChange], list[ConfigChange]]:
        """Configuration changes and unaccepted changes of every interrupted unit run inside an
        open pool of `wave_events`, inspected before the wave journals `run_started` or runs any step."""
        changes: list[ConfigChange] = []
        unaccepted: list[ConfigChange] = []
        pool_nids = list(
            dict.fromkeys(ev.node_id for ev in wave_events if isinstance(ev, PoolStartedEvent))
        )
        for pool_nid in pool_nids:
            for prior in pool_passes(wave_events, pool_nid):
                if prior.ended is not None:
                    continue
                for unit_id in prior.units:
                    if unit_id in prior.unit_ends:
                        continue
                    unit_run_id = prior.unit_runs.get(unit_id)
                    if not unit_run_id:
                        continue
                    unit_journal = EventJournal(self.runs_dir / unit_run_id)
                    if not unit_journal.events_path.is_file():
                        continue
                    unit_events = unit_journal.read_events()
                    if unit_journal.reconstruct().status != "interrupted":
                        continue
                    # the pool journals a removed lane only once it runs: ask the provider here
                    lanes = functools.partial(existing_lane_tasks, self.runs_dir, self.workspace)
                    if unit_run_finish(self.runs_dir, unit_journal, wave_events, kept=lanes).overtaken:
                        continue  # the pool does not continue it
                    first_task_id = (prior.unit_tasks.get(unit_id) or [unit_id])[0]
                    task: Task | None = Task(id=first_task_id, title=first_task_id)
                    if self.tasks is not None:
                        with contextlib.suppress(KeyError):
                            task = self.tasks.get_task(first_task_id)
                    unit_changes = self._resume_changes(
                        unit_events, task=task, lane=f"lane-{unit_id}", base=self.base_ref
                    )
                    changes.extend(unit_changes)
                    unaccepted.extend(unaccepted_changes(unit_events, unit_changes))
        return _dedup_changes(changes), _dedup_changes(unaccepted)

    async def run_wave(self, *, only_task: str | None = None, resume: bool = False) -> WaveOutcome:
        """Run this wave workflow as one wave run, or continue the wave run that waits.

        Refuses what it cannot start (`refuse_wave`). An interrupted wave run of the runs directory
        is continued from its journal, and with `resume` so is a failed one of this workflow; a
        failed one otherwise blocks (`wave_to_continue`). Else it fixes the wave's units, then walks
        the entry flow and, unless `--no-land`, the land flow on the wave lane. Raises `EmptyWave`,
        starting nothing, when the intake admits no task, and `NoWaveToResume` when `resume` finds
        no wave run to continue. However the wave run ends, its board writes are committed."""
        reason = "dopflow wave run"
        with contextlib.ExitStack() as owned:

            def own(lock: contextlib.AbstractContextManager[Ownership]) -> None:
                try:
                    owned.enter_context(lock)
                except OwnedElsewhere as exc:
                    raise WaveRefused(str(exc)) from exc

            own(runs_dir_lock(self.runs_dir))  # of two waves that start at once, one proceeds
            try:
                outcome = await self._run_wave(only_task=only_task, resume=resume, own=own)
                reason = f"dopflow wave run {outcome.run_id}"
                return outcome
            finally:
                self._commit_board(reason, scope="wave")

    async def _run_wave(
        self,
        *,
        only_task: str | None,
        resume: bool,
        own: Callable[[contextlib.AbstractContextManager[Ownership]], None],
    ) -> WaveOutcome:
        """`run_wave` without the board commit at its end; `own` holds a lock until the wave ends."""
        state_file = _WaveStateFile(self, "")
        state_file.refuse_if_taken()  # first: a wave another process runs is no interrupted one
        pending: EventJournal | None = None
        with contextlib.suppress(WaveRefused):  # raised again below, after the workflow's own refusals
            pending = self.wave_to_continue(resume=resume)
        if pending is not None:
            kept = parse_intake_filters(pending.reconstruct().intake_filters)
            if self.intake_filters and set(self.intake_filters) != set(kept):
                started = f"--intake {','.join(map(str, kept))}" if kept else "no --intake"
                raise WaveRefused(
                    f"wave run {pending.run_id} waits to be continued and started with {started}, not with "
                    f"--intake {','.join(map(str, self.intake_filters))}; continue it without --intake, or "
                    f"close it first with dop close {pending.run_id}"
                )
            if kept != self.intake_filters:  # a continued wave keeps the filters it started with
                return await self._with_intake(kept)._run_wave(only_task=only_task, resume=resume, own=own)
        if pending is not None and (engine := self._continuing(pending)) is not self:
            # the journaled workflow alone decides: its refusals are not this workflow's to overrule
            try:
                return await engine._run_wave(only_task=only_task, resume=resume, own=own)
            finally:
                if engine.tasks is not self.tasks:
                    engine._commit_board(f"dopflow wave run {pending.run_id}", scope="wave")
        self.refuse_wave()
        self.reconcile_board()
        waiting = self.wave_to_continue(resume=resume)
        if waiting is None and resume:
            raise NoWaveToResume("no interrupted or failed wave run to continue; dop run starts a new wave")
        if waiting is not None and only_task is not None:
            raise WaveRefused(
                f"wave run {waiting.run_id} waits to be continued, which dop run does without --only; "
                f"--only starts a new wave, so close it first with dop close {waiting.run_id}"
            )
        if only_task is not None:
            only_task = self._read_task(only_task).id  # the board's spelling, which the units hold
        if self.router is None:
            self.default_harness()  # stops before the first node when no harness resolves
        actor = self.actor()
        resume_plan: list[ResumePlanItem] = []
        resume_changes: list[ConfigChange] = []
        unaccepted: list[ConfigChange] = []
        stop_unaccepted: list[ConfigChange] = []
        if waiting is not None:
            journal = waiting
            own(run_lock(self.runs_dir, journal.run_id))
            events_before = journal.read_events()
            before = journal.reconstruct()
            if before.status == "closed":  # by a `dop close` since it was found
                raise WaveRefused(f"wave run {journal.run_id} is closed and cannot be continued")
            units = list(before.wave_units or [])
            self._wave_only = any(isinstance(e, RunStartedEvent) and e.wave_only for e in events_before)
            unit_tasks = {k: list(v) for k, v in (before.wave_unit_tasks or {}).items()}
            resume_changes = self._resume_changes(
                events_before, task=None, lane=wave_lane(journal.run_id), base=self.base_ref
            )
            unaccepted = unaccepted_changes(events_before, resume_changes)
            unit_changes, unit_unaccepted = self._open_pool_unit_changes(events_before)
            plan_changes = _dedup_changes([*resume_changes, *unit_changes])
            stop_unaccepted = _dedup_changes([*unaccepted, *unit_unaccepted])
            change_action: Literal["warn", "stop", "accept"] = "warn"
            if self.workflow.resume.on_change == "stop" and stop_unaccepted:
                change_action = "accept" if self.accept_changes else "stop"
            elif self.accept_changes and stop_unaccepted:
                change_action = "accept"
            resume_plan = _describe_resume_plan(
                before,
                router=self.router,
                harness_override=self.harness_override,
                on_harness_switch=self.on_harness_switch,
                changes=plan_changes,
                change_action=change_action,
            )
        else:
            found = self.wave_units(only_task)
            if not found:
                raise EmptyWave("the intake admits no task: no wave starts")
            units = [u.id for u in found]
            self._wave_only = only_task is not None
            unit_tasks = _unit_tasks_map(found)
            journal = EventJournal(self.runs_dir / new_run_id(runs_dir=self.runs_dir))
            own(run_lock(self.runs_dir, journal.run_id))
        resumed = waiting is not None
        if resume_plan and self.on_resume_plan is not None:
            self.on_resume_plan(resume_plan)
        if resumed and self.workflow.resume.on_change == "stop" and stop_unaccepted and not self.accept_changes:
            raise ResumeConfigChanged(
                journal.run_id, stop_unaccepted, command=self._accept_command(only_task=None, wave=True)
            )
        started_monotonic = time.monotonic()
        journal.listener = self._journal_listener()
        land_branch = (
            self._render_land_branch({"wave": {"id": journal.run_id, "units": list(units)}, "run": {"id": journal.run_id}})
            or ""
        )
        if land_branch and self.workspace is not None:
            check_target = getattr(self.workspace, "check_branch_target", None)
            if check_target is not None:
                try:
                    check_target(land_branch)
                except Exception as exc:
                    raise WaveRefused(str(exc)) from exc
        wave = WaveInfo(id=journal.run_id, units=units, unit_tasks=unit_tasks, land_branch=land_branch)
        self._wave_by_run[journal.run_id] = wave
        state_file.run_id = journal.run_id
        self._wave_state = state_file
        lane = wave_lane(journal.run_id)
        # a continued wave keeps the base its first start resolved, whatever the base checkout is on now
        first_start = next((e for e in events_before if isinstance(e, RunStartedEvent)), None) if resumed else None
        run_base = self._journaled_base(first_start)
        base = self.base_ref if run_base is None else run_base.commit or run_base.name
        ws = (
            self.workspace.acquire(lane, base)
            if self.workspace is not None
            else Workspace(lane=lane, path=self.workflow_dir, base_name=base)
        )
        if first_start is not None and first_start.base_commit is not None:
            ws = ws.model_copy(update={"base_ref": first_start.base_commit})
        if run_base is None:
            run_base = self._resolved_base(ws)
        ws = ws.model_copy(update={"base_name": run_base.name})
        # the wave's stand-in task: it keys the wave's nodes and is no board task
        task = Task(id=journal.run_id, title=f"wave {journal.run_id}")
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
        journal.append(
            RunStartedEvent(
                run_id=journal.run_id,
                workflow=self.workflow.name,
                entry=self.workflow.entry,
                workflow_file=workflow_file,
                policy_file=policy_file,
                dopflow_version=__version__,
                dopflow_commit=code_commit,
                dopflow_dirty=code_dirty,
                route_override=self.router.route_override if self.router is not None else None,
                base_commit=ws.base_ref,
                base_name=ws.base_name,
                run_base=run_base,
                resumed=resumed,
                wave_units=units,
                wave_unit_tasks=unit_tasks or None,
                wave_only=only_task,
                worktree=ws.path.name or None,
                intake_filters=[str(f) for f in self.intake_filters] or None,
                actor=actor,
                recorded_outputs=self.workflow.recorded_outputs or None,
            )
        )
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
        state_file.write()
        # read after this start is journaled: a failed wave run's last failed node runs again
        run = LiveRun(
            task=task,
            ws=ws,
            journal=journal,
            replay=journal.replay_log(),
            fresh=not resumed,
            wave=wave,
            landing_base=None if wave.land_branch else run_base,
        )
        if not resumed:
            self._notify_round_started(journal, units)
        run_units: list[UnitEnd] = []
        self._wave_units_ended = run_units
        self._wave_owed_closed = []

        ok = True
        error: str | None = None
        parked: _RunParked | None = None
        land = self.workflow.scheduler.land if self.land else None
        landed = False
        land_skipped: str | None = None
        # held until `dop wave update --prompts`; the tasks the wave creates from here on read the same
        held = self._snapshot_wave_prompts()
        frozen = frozen_prompts.set(held)
        refresher = asyncio.create_task(state_file.keep_current(self.wave_state_refresh_s))
        updater = asyncio.create_task(self._serve_updates(journal, held))
        try:
            for flow_name in (self.workflow.entry, *([land] if land else [])):
                if flow_name == land and not (wave.landed or wave.landed_tasks):
                    land_skipped = f"no unit landed on the wave lane: the land flow '{land}' is skipped"
                    journal.append(LandSkippedEvent(flow=flow_name, reason=land_skipped))
                    continue
                run.landing = flow_name == land
                if flow_name == land and wave.land_branch:
                    check_target = getattr(self.workspace, "check_branch_target", None)
                    if check_target is not None:
                        try:
                            check_target(wave.land_branch)
                        except Exception as exc:  # noqa: BLE001 - the operator's checkout holds the target
                            raise _RunParked(f"{exc}; then dop resume continues the wave") from None
                    try:
                        land_ws = self._acquire_land_branch(wave.land_branch, run_base.name)
                    except Exception as exc:  # noqa: BLE001 - workspace provider failure must end the wave cleanly
                        problem = f"cannot acquire integration branch '{wave.land_branch}': {exc}"
                        if self._base_gone(run_base):
                            raise _RunParked(
                                f"{problem}; restore branch {run_base.branch}, then dop resume continues the wave"
                            ) from None
                        raise _FlowFailure(problem) from None
                    run.ws = run.ws.model_copy(
                        update={"base_dir": land_ws.path, "base_name": land_ws.branch or wave.land_branch}
                    )
                    ws = run.ws
                await self._run_flow(run, flow_name=flow_name)
                landed = flow_name == land
            skipped = None if self.land else self.workflow.scheduler.land
            if skipped is not None and not self._land_reached_base(journal.read_events()):
                # journaled only: the wave lane holds the units' work, so it stays (`land_skipped`)
                journal.append(LandSkippedEvent(flow=skipped, reason=f"--no-land: the land flow '{skipped}' is skipped"))
        except _FlowFailure as exc:
            ok, error = False, str(exc)
        except _TaskParked as exc:
            ok, error = False, f"a wave step delivered task.park, and a wave has no task to park: {exc.park.reason}"
        except _RunParked as exc:
            parked = exc
        except asyncio.CancelledError:
            state_file.write(stopped=True, stop_reason="cancelled; the wave run is interrupted")
            raise
        except ResumeConfigChanged as exc:
            state_file.write(stopped=True, stop_reason=str(exc))
            raise
        finally:
            refresher.cancel()
            updater.cancel()
            frozen_prompts.reset(frozen)
        self._settle_loop_ends(run)
        if parked is not None:
            state_file.write(stopped=True, stop_reason=str(parked))
            return WaveOutcome(
                run_id=journal.run_id,
                ok=False,
                parked=True,
                parked_account=parked.account,
                parked_until=parked.until,
                error=str(parked),
                units=run_units,
                events_path=journal.events_path,
                state=journal.reconstruct(),
            )
        if ok and landed:
            self._warn_landed_dirty(run)
        # the wave's duration sums its segments: the ones before this start come from the journal
        prior_ms = sum(run_segments_ms(journal.read_events())[:-1])
        owed = self._wave_owed(run, ok=ok, landed=landed, error=error)
        journal.append(
            RunCompletedEvent(
                run_id=journal.run_id,
                ok=ok,
                duration_ms=prior_ms + int((time.monotonic() - started_monotonic) * 1000),
                error=error,
                board_owed=[*self._wave_owed_closed, *owed],
            )
        )
        board_error = self._wave_transitions(run, owed)
        self._notify_round_ended(run, ok=ok, landed=landed and ok, error=error, units=units)
        # a wave that skipped its land flow has nothing to land: the provider releases its lane
        # unless the wave's own steps left work there
        self._release_lane(task, ws, journal, ok=ok, landed=landed or land_skipped is not None)
        state_file.write(stopped=True, stop_reason="the wave ended " + ("ok" if ok else "failed"))
        return WaveOutcome(
            run_id=journal.run_id,
            ok=ok,
            landed=landed and ok,
            error=error,
            board_error=board_error,
            land_skipped=land_skipped,
            units=run_units,
            events_path=journal.events_path,
            state=journal.reconstruct(),
        )

    def _wave_owed(self, run: LiveRun, *, ok: bool, landed: bool, error: str | None) -> list[OwedTransition]:
        """What the wave run's end owes the tasks that landed on the wave lane: `landed` once the
        wave landed on its base, `failure` with a note naming the wave run once the wave failed."""
        assert run.wave is not None
        if self.tasks is None or (ok and not landed):
            return []
        wave_id = run.journal.run_id
        reason = error or "the wave failed"
        owed: list[OwedTransition] = []
        for task_id in run.wave.landed_tasks:
            if ok:
                item = OwedTransition(
                    task_id=task_id, event="landed", met=run.wave.met_criteria.get(task_id, MetCriteria())
                )
                if self.workflow.tasks.transitions.for_event("landed") is None:
                    continue
            else:
                item = OwedTransition(
                    task_id=task_id,
                    event="failure",
                    note=f"dopflow wave run {wave_id} failed: {truncate_tail(reason, 500)}",
                    reason=reason,
                )
                if not self._configured(item):
                    continue
            owed.append(item)
        return owed

    def _wave_transitions(self, run: LiveRun, owed: list[OwedTransition]) -> str | None:
        """Write what the wave's end owes; the board errors, one failed write hiding no other."""
        assert run.wave is not None
        errors: list[str] = []
        for item in owed:
            assert self.tasks is not None
            try:
                task = self.tasks.get_task(item.task_id)
            except Exception as exc:  # noqa: BLE001 - one failed board read must not hide the others
                errors.append(f"{item.task_id}: board transition {item.event} failed: {exc}")
                continue
            if failed := self._try_owed(item, task, run.journal, run.outputs, fresh=True, wave=run.wave):
                errors.append(f"{item.task_id}: {failed}")
        return "; ".join(errors) or None

    # -------------------------------------------------------------- pools

    def _forget_gone_lane(self, run: LiveRun, nid: str, unit_id: str, kept: dict[str, list[str]]) -> bool:
        """When the workspace provider says the lane of `unit_id` is gone, journal `kept_lane_gone`
        for what unit runs left on it, and take that out of `kept`. A provider without
        `has_lane`, or one that cannot tell, leaves it to the journals. A task the board shows as
        done is not named as lost; one whose status cannot be read counts as not done, so a failing
        board ends no wave here. True when the event is journaled.

        Of a unit run of this wave that is still to be continued, only the passes that reached the
        wave lane stay; the others went with the lane (`lost_passes`), and so did the work of its
        pass under way (`pass_under_way`) unless the land flow merged it."""
        lane = f"lane-{unit_id}"
        events = run.journal.read_events()
        ends = [e for e in events if isinstance(e, UnitRunEndedEvent)]
        ended = {e.run_id for e in ends}
        unended = dict.fromkeys(
            e.run_id
            for e in events
            if isinstance(e, UnitRunStartedEvent) and e.unit == unit_id
            if e.run_id is not None and e.run_id not in ended
        )
        runs = [EventJournal(self.runs_dir / run_id) for run_id in unended]
        continued = [j for j in runs if j.reconstruct().status == "interrupted"]
        if (unit_id not in kept and not continued) or not lane_is_gone(self.workspace, unit_id):
            return False
        on_wave = {t for e in ends if e.unit == unit_id for t in e.landed_tasks}
        for journal in runs:
            on_wave.update(landed_on_wave_lane(self.runs_dir, journal))
        own: set[str] = set()
        under_way: list[str] = []
        for journal in continued:
            merged = self._merged_onto_wave_lane(journal.read_events())
            # `land_per: unit` journals no landed pass before its whole land flow ran
            own.update(journal.reconstruct().passed_tasks if merged else landed_passes(journal))
            if merged:  # the merge carried what earlier unit runs had left on the lane, too
                own.update(t for t in kept.get(unit_id, []) if t not in on_wave)
            tasks = pass_under_way(journal)
            if not tasks or lost_under_way(self.runs_dir, journal):  # named once
                continue
            # the nodes of a pass carry the task id of its lead
            if not self._merged_onto_wave_lane([e for e in journal.read_events() if getattr(e, "task_id", None) == tasks[0]]):
                under_way.extend(tasks)
        gone = [t for t in kept.get(unit_id, []) if t not in own]
        if not gone and not under_way:
            return False
        try:
            self._read_board_again()  # the status may have changed while the wave ran
        except Exception as exc:  # noqa: BLE001 - the statuses as last read decide
            log.warning("cannot read the board again for %s: %s: %s", lane, type(exc).__name__, exc)
        lost = list(dict.fromkeys([*gone, *under_way]))
        done = [t for t in lost if self._shown_done(t)]
        run.journal.append(
            KeptLaneGoneEvent(
                node_id=nid,
                unit=unit_id,
                lane=lane,
                tasks=[t for t in lost if t not in on_wave and t not in done],
                on_wave_lane=[t for t in gone if t in on_wave],
                under_way=under_way,
                done=done,
            )
        )
        # only now: a lane forgotten without its event would still be on the journals
        kept[unit_id] = [t for t in kept.get(unit_id, []) if t in own]
        if not kept[unit_id]:
            del kept[unit_id]
        return True

    def _merged_onto_wave_lane(self, events: list[JournalEvent]) -> bool:
        """Whether the land flow of a unit run wrote its wave lane in `events`, those of the whole
        unit run or of one pass."""
        return self.workflow.scheduler.land is not None and self._land_reached_base(events)

    def _shown_done(self, task_id: str) -> bool:
        """Whether the board shows `task_id` as done; a task it does not hold is not."""
        if self.tasks is None:
            return False
        try:
            return is_done(self.tasks.get_task(task_id))
        except KeyError:
            return False
        except Exception as exc:  # noqa: BLE001 - unknown counts as not done, so the task is named
            log.warning("cannot read task %s from the board: %s: %s", task_id, type(exc).__name__, exc)
            return False

    def _lanes_to_check(self, units: Iterable[str], kept: dict[str, list[str]], *, over_wave: bool) -> list[str]:
        """The units whose lane a pool looks for: `units`, and in a wave over every unit the intake
        admits also each other one whose kept lane holds a task of this board, so that a removed
        lane is named though the pool takes nothing of its unit. A runs directory other boards
        share keeps lanes this one says nothing about."""
        checked = list(units)
        if over_wave and not self._wave_only and self.tasks is not None and kept:
            on_board = {t.id for t in self.tasks.list_tasks()}
            checked += [u for u, held in kept.items() if on_board.intersection(held)]
        return list(dict.fromkeys(checked))

    def _pool_concurrency(self, step: StepSpec) -> int:
        """How many unit runs a pool runs at once: `--concurrency`, else its `concurrency`, else 1,
        capped by the accounts' combined `max_concurrent`."""
        n = self.concurrency if self.concurrency is not None else (step.concurrency or 1)
        cap = accounts_cap(self.router, self.harness_override)
        return max(1, min(n, cap)) if cap is not None else n

    def _unit_flow(self, step: StepSpec, task: Task) -> str:
        """The flow a unit run of `step` walks: the pool's flow, or an experiment arm's flow."""
        assert step.run is not None
        if self.router is not None and not self.harness_override:
            match = self.router.experiment_for(RouteRequest(kind="task", tier=task.tier, task_id=task.id))
            if match is not None and match[2].flow in self.workflow.flows:
                return match[2].flow
        return step.run

    async def _run_pool(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> None:
        """Start a unit run per unit of the pool, by the wave's start order and the pool's
        concurrency; deliver `<pool id>.landed` and `<pool id>.not_landed`. A unit waits for the
        units of the wave it depends on to land, and with `conflict_rule: hard-paths` for the
        running units whose paths overlap its own; a unit that can no longer start does not land.

        With `intake: live` it reads the board again after each ended unit run, every `intake_poll_s`
        while a lane is free, and before it ends, and takes in what the intake admits then."""
        wave = run.wave
        if wave is None or not run.is_wave_run:
            raise _FlowFailure(f"pool step '{step.step_id}' runs only in a wave run")
        nid = f"{flow_name}/{step.step_id}"
        # a resume continues the pass the wave journal holds for this run of the pool
        index = run.pool_passes.get(nid, 0)
        run.pool_passes[nid] = index + 1
        passes = pool_passes(run.journal.read_events(), nid)
        prior = passes[index] if index < len(passes) else None
        if prior is not None and prior.ended is not None:
            self._restore_pool(run, step, prior)
            return
        missing: dict[str, str] = {}
        order: PoolOrder
        intake: PoolIntake
        # the units the intake gave the wave; a pool over a declared output, such as fix tasks of the
        # wave's review, loads nothing, and a soft stop leaves it to finish the wave
        over_wave = (step.items or "").strip() == WAVE_UNITS
        manual_order: list[str] | None = None
        if prior is None:
            items = (step.items or "").strip()
            tasks, kept_out = self._pool_tasks(step, self._pool_items(run, step))
            units = list(tasks)
            unit_tasks = {u: [t.id for t in ts] for u, ts in tasks.items() if [t.id for t in ts] != [u]}
            order, order_source = (
                (self.order, "cli") if self.order is not None else (step.order or "critical-path", "workflow")
            )
            intake, intake_source = (
                ("fixed", "only")
                if self._wave_only
                else (self.intake_mode, "cli")
                if self.intake_mode is not None
                else (step.intake or "fixed", "workflow")
            )
            run.journal.append(
                PoolStartedEvent(
                    node_id=nid,
                    units=units,
                    items=items,
                    kept_out=kept_out,
                    unit_tasks=unit_tasks,
                    titles=_titles(t for ts in tasks.values() for t in ts),
                    order=order,
                    order_source=order_source,
                    intake=intake if over_wave else None,
                    intake_source=intake_source if over_wave else None,
                )
            )
        else:
            # the pool had started: its units come from the journal, never from `items:` again
            units = list(prior.units)
            unit_tasks = {k: list(v) for k, v in prior.unit_tasks.items()}
            tasks, missing = self._pool_resume_tasks(step, units, prior)
            # a resume keeps the order the pool started with unless --order is given again
            if self.order is not None:
                order = self.order
                manual_order = None
                run.journal.append(PoolOrderEvent(node_id=nid, order=order))
            else:
                order = prior.order or step.order or "critical-path"
                manual_order = list(prior.manual_order) if prior.manual_order is not None else None
            intake = prior.intake
            if over_wave and self.intake_mode is not None and not self._wave_only:
                intake = self.intake_mode
                run.journal.append(PoolIntakeEvent(node_id=nid, intake=intake))
        live = over_wave and intake == "live" and self.tasks is not None
        task_units = {t: u for u in units for t in unit_tasks.get(u, [u])}
        seed = {k: v for k, v in run.outputs.items() if k not in _FAILURE_KEYS}
        # the tasks each unit's kept lane holds from earlier unit runs, read once for the pool
        kept = kept_lane_tasks(self.runs_dir) if self.workflow.units.by != "task" else {}
        for unit_id in self._lanes_to_check(units, kept, over_wave=over_wave):
            self._forget_gone_lane(run, nid, unit_id, kept)
        limit = self._pool_concurrency(step)
        state = self._wave_state
        if state is not None:
            state.lanes = limit

        landed: list[str] = []
        not_landed: list[str] = []
        not_landed_tasks: set[str] = set()
        pending = list(units)
        running: dict[asyncio.Task[UnitEnd], str] = {}
        # unit runs parked on an account limit whose reset lies beyond the wait: no unit starts
        # while one is held, and the wave parks once nothing runs
        held: dict[str, UnitEnd] = {}
        # unit runs parked without an account limit wait for a person: other units start on, and
        # the wave parks once nothing else can run
        aside: dict[str, UnitEnd] = {}
        # the reset each unit's wait was for: a unit that parks again on it is held
        waited: dict[str, int] = {}

        def parked(result: UnitEnd, *, again: bool) -> None:
            """Wait for the reset of a unit run parked on an account limit and continue it, or hold
            it while the reset lies beyond the wait; `again` re-checks a held unit."""
            wait_s = self._reset_wait(result, waited.get(result.unit_id))
            if wait_s is None and again:
                return
            is_quota = result.parked_account is not None or result.parked_until is not None
            run.journal.append(
                UnitRunParkedEvent(
                    node_id=nid,
                    unit=result.unit_id,
                    run_id=result.run_id,
                    account=result.parked_account,
                    until=result.parked_until,
                    wait_seconds=self._until_s(result.parked_until),
                    reason=None if is_quota else result.error,
                    waits=wait_s is not None,
                )
            )
            if wait_s is None:
                (held if is_quota else aside)[result.unit_id] = result
                status = "interrupted"
            else:
                held.pop(result.unit_id, None)
                assert result.parked_until is not None
                waited[result.unit_id] = result.parked_until
                job = asyncio.ensure_future(
                    self._unit_run(
                        run, nid, step, result.unit_id, tasks[result.unit_id], seed, resume=result.run_id, wait_s=wait_s
                    )
                )
                running[job] = result.unit_id
                status = "waiting"
            if state is not None:
                state.units.setdefault(result.unit_id, {}).update(
                    status=status, error=result.error, until=result.parked_until
                )
                state.write()

        dropped: set[str] = set(prior.dropped) if prior is not None else set()
        # the task each ended unit stopped at; a unit that never ran has none
        stopped: dict[str, str] = {}
        # ended units whose stopped task was seen outside the intake since: only a board change after
        # the end brings a unit back by itself, so one whose task stays admitted does not run forever
        released: set[str] = set()
        # a live pool reads the board when this is set, or at `next_load` while a lane is free
        check_board = prior is not None
        next_load = time.monotonic() + self.intake_poll_s

        def keep_landed(unit_id: str, landed_tasks: list[str], met: dict[str, MetCriteria], *, unit_landed: bool) -> None:
            if unit_landed and unit_id not in landed:
                landed.append(unit_id)
                wave.landed.append(unit_id)
            wave.landed_tasks.extend(t for t in landed_tasks if t not in wave.landed_tasks)
            wave.met_criteria.update(met)

        def settle(result: UnitEnd) -> None:
            if not result.landed:
                not_landed.append(result.unit_id)
                if result.status != "not_started":
                    stopped[result.unit_id] = stopped_task(
                        self.runs_dir, result.run_id, unit_tasks.get(result.unit_id, [result.unit_id])
                    )
            keep_landed(result.unit_id, result.landed_tasks, result.met_criteria, unit_landed=result.landed)
            not_landed_tasks.update(
                t for t in unit_tasks.get(result.unit_id, [result.unit_id]) if not result.landed and t not in wave.landed_tasks
            )
            self._wave_units_ended.append(result)
            if state is not None:
                state.units.setdefault(result.unit_id, {}).update(
                    status=result.status, error=result.error, lane=f"lane-{result.unit_id}"
                )
                state.write()

        def end(result: UnitEnd) -> None:
            settle(result)
            run.journal.append(
                UnitRunEndedEvent(
                    node_id=nid,
                    unit=result.unit_id,
                    run_id=result.run_id,
                    landed=result.landed,
                    status=result.status,
                    error=result.error,
                    landed_tasks=result.landed_tasks,
                    met_criteria=result.met_criteria,
                )
            )
            self._notify_unit_ended(
                run.journal,
                run.ws.path,
                round_id=wave.id,
                unit_id=result.unit_id,
                run_id=result.run_id,
                status=result.status,
                landed=result.landed,
                error=result.error,
            )

        def returned(result: UnitEnd) -> None:
            nonlocal check_board
            check_board = True
            if result.status == "interrupted" and result.run_id is not None:
                parked(result, again=False)
            else:
                end(result)

        resume_runs: dict[str, str] = {}  # interrupted unit runs the pool continues, by unit
        # units left out as other runs of the workflow file completed them: only a refresh takes them back
        overtaken: set[str] = set()
        # when the pool took in each unit added after its start: only runs since then count for it
        added_at = {
            ev.unit: ev.ts
            for ev in run.journal.read_events()
            if isinstance(ev, PoolUnitAddedEvent) and ev.node_id == nid
        }

        def finish_of(unit_id: str, unit_run: str | None) -> UnitFinish:
            """What other runs completed of the unit: of its unit run `unit_run`, else of a unit
            that started none, after the wave run started. Both count the tasks on the unit's kept
            lane as the unit's to land."""
            if unit_run is not None:
                unit_journal = EventJournal(self.runs_dir / unit_run)
                return unit_run_finish(self.runs_dir, unit_journal, run.journal.read_events())
            return unit_finish(
                self.runs_dir,
                run.journal,
                unit_tasks.get(unit_id, [unit_id]),
                landed=wave.landed_tasks,
                since=added_at.get(unit_id),
                unit_id=unit_id,
                kept=kept.get(unit_id, []),
            )

        def leave_out(unit_id: str, unit_run: str | None, finish: UnitFinish) -> None:
            """End a unit of a continued wave without running it, as other runs completed it; an
            interrupted unit run stays open until `dop close`, and what it landed on the wave lane
            stays landed."""
            overtaken.add(unit_id)
            note = finished_note(finish.by)
            landed_tasks: list[str] = []
            met: dict[str, MetCriteria] = {}
            if unit_run is None:
                why = f"not started: {note}"
            else:
                unit_journal = EventJournal(self.runs_dir / unit_run)
                state = unit_journal.reconstruct()
                why = f"unit run {unit_run} is not continued: {note}"
                if state.status != "closed":
                    why += _close_advice(unit_run)
                landed_tasks, met = self._landed_by(unit_journal)
            end(
                UnitEnd(
                    unit_id=unit_id,
                    pool=step.step_id,
                    run_id=unit_run,
                    landed=False,
                    status="not_started",
                    error=why,
                    landed_tasks=landed_tasks,
                    met_criteria=met,
                )
            )

        if prior is not None:
            for earlier in prior.earlier_ends:
                keep_landed(
                    earlier.unit, earlier.landed_tasks, dict(earlier.met_criteria), unit_landed=earlier.landed
                )
            pending = []
            for unit_id in units:
                if (journaled := prior.unit_ends.get(unit_id)) is not None:
                    if journaled.status == "not_started" and finish_of(unit_id, journaled.run_id).overtaken:
                        overtaken.add(unit_id)
                    settle(
                        UnitEnd(
                            unit_id=unit_id,
                            pool=step.step_id,
                            run_id=journaled.run_id,
                            landed=journaled.landed,
                            status=journaled.status,
                            error=self._standing_error(journaled),
                            landed_tasks=_ended_landed_tasks(journaled, unit_tasks.get(unit_id, [unit_id])),
                            met_criteria=dict(journaled.met_criteria),
                        )
                    )
                elif unit_id in missing:
                    gone = UnitEnd(
                        unit_id=unit_id, pool=step.step_id, landed=False, status="not_started", error=missing[unit_id]
                    )
                    if (unit_run := prior.unit_runs.get(unit_id)) is not None:
                        # what its unit run landed stays on the wave lane
                        gone.run_id = unit_run
                        journal = EventJournal(self.runs_dir / unit_run)
                        state_of = journal.reconstruct()
                        if state_of.status in ("closed", "interrupted"):
                            gone.landed_tasks, gone.met_criteria = self._landed_by(journal)
                        else:  # its `run_completed` names what it landed
                            gone.landed_tasks = list(state_of.landed_tasks)
                            gone.met_criteria = self._met_criteria_of(journal, state_of, gone.landed_tasks)
                    end(gone)
                elif (unit_run := prior.unit_runs.get(unit_id)) is None:
                    pending.append(unit_id)
                elif (result := self._unit_end_from_journal(run, step, tasks[unit_id], unit_run)) is not None:
                    end(result)
                else:
                    resume_runs[unit_id] = unit_run
            pending = [*resume_runs, *pending]
            released.update(not_landed)  # the board may have changed while no one watched
        if not run.fresh:
            for unit_id in list(pending):
                finish = finish_of(unit_id, resume_runs.get(unit_id))
                if finish.overtaken:
                    pending.remove(unit_id)
                    leave_out(unit_id, resume_runs.pop(unit_id, None), finish)
                elif finish.by:
                    log.warning(
                        "pool '%s' runs unit %s, though %s: %s not completed",
                        step.step_id, unit_id, finished_note(finish.by), ", ".join(finish.left),
                    )
        # unit runs an earlier start of the wave set aside: continued after every other unit
        set_aside = set(prior.set_aside) if prior is not None else set()

        def waiting_order() -> list[str]:
            waiting = [u for u in pending if u not in resume_runs]
            if manual_order is not None:
                ordered = [u for u in manual_order if u in waiting]
                ordered.extend(u for u in waiting if u not in ordered)
                return ordered
            return pool_start_order({u: tasks[u] for u in waiting}, order)

        # commands that failed to apply: how often, and when the pool tries them again
        failures: dict[str, int] = {}
        retry_at: dict[str, float] = {}

        def apply_commands() -> None:
            try:
                commands = open_wave_commands(run.journal.run_dir)
            except Exception as exc:  # noqa: BLE001 - the next poll reads the file again
                log.warning("pool '%s' cannot read its wave commands: %s", step.step_id, exc)
                return
            for cmd in commands:
                if cmd.node_id != nid or time.monotonic() < retry_at.get(cmd.id, 0.0):
                    continue
                try:
                    apply_command(cmd)
                except Exception as exc:  # noqa: BLE001 - a command must not cancel the running units
                    failures[cmd.id] = failures.get(cmd.id, 0) + 1
                    log.warning(
                        "pool '%s' cannot apply %s (try %d of %d): %s",
                        step.step_id, cmd.event, failures[cmd.id], _COMMAND_TRIES, exc,
                    )
                    if failures[cmd.id] < _COMMAND_TRIES:
                        retry_at[cmd.id] = time.monotonic() + self.wave_poll_s
                        continue
                    mark_wave_command_done(
                        run.journal.run_dir, cmd.id, applied=False,
                        reason=f"failed {_COMMAND_TRIES} times: {exc}",
                    )

        def apply_command(cmd: WaveCommand) -> None:
            nonlocal manual_order
            if isinstance(cmd, WaveAddCommand):
                if cmd.unit in units:
                    mark_wave_command_done(run.journal.run_dir, cmd.id, applied=False, reason="unit already in pool")
                    return
                if self.tasks is None:
                    unit_id = cmd.unit
                    found_tasks = [Task(id=t, title=t) for t in (cmd.tasks or [cmd.unit])]
                else:
                    self._read_board_again()
                    try:
                        task = self.tasks.get_task(cmd.task_id)
                    except KeyError:
                        mark_wave_command_done(
                            run.journal.run_dir, cmd.id, applied=False, reason=f"{cmd.task_id} not on the board"
                        )
                        return
                    if (reason := self.rules.intake(task)) is not None:
                        mark_wave_command_done(
                            run.journal.run_dir, cmd.id, applied=False, reason=f"intake refused: {reason}"
                        )
                        return
                    admitted, _ = select_tasks(self.tasks.list_tasks(), self.rules)
                    formed = [u for u in self.rules.units(admitted) if cmd.task_id in u.tasks]
                    if not formed:
                        mark_wave_command_done(
                            run.journal.run_dir, cmd.id, applied=False, reason=f"{cmd.task_id} formed no unit"
                        )
                        return
                    unit_id = formed[0].id
                    if unit_id in units:
                        mark_wave_command_done(
                            run.journal.run_dir, cmd.id, applied=False, reason="unit already in pool"
                        )
                        return
                    by_id = {t.id: t for t in admitted}
                    try:
                        found_tasks = in_dependency_order([by_id[i] for i in formed[0].tasks])
                    except ValueError as exc:
                        mark_wave_command_done(run.journal.run_dir, cmd.id, applied=False, reason=str(exc))
                        return
                tids = [t.id for t in found_tasks]
                units.append(unit_id)
                pending.append(unit_id)
                tasks[unit_id] = found_tasks
                if tids != [unit_id]:
                    unit_tasks[unit_id] = tids
                for tid in tids:
                    task_units[tid] = unit_id
                if manual_order is not None and unit_id not in manual_order:
                    manual_order.append(unit_id)
                dropped.difference_update(tids)
                run.journal.append(
                    PoolUnitAddedEvent(
                        node_id=nid,
                        unit=unit_id,
                        unit_tasks=tids if tids != [unit_id] else [],
                        titles=_titles(found_tasks),
                        source="add",
                    )
                )
                mark_wave_command_done(run.journal.run_dir, cmd.id, applied=True)
            elif isinstance(cmd, WaveDropCommand):
                if cmd.unit not in pending or cmd.unit in resume_runs:
                    mark_wave_command_done(
                        run.journal.run_dir, cmd.id, applied=False, reason="unit is not waiting"
                    )
                    return
                pending.remove(cmd.unit)
                if cmd.unit in units:
                    units.remove(cmd.unit)
                removed_tasks = unit_tasks.pop(cmd.unit, [cmd.unit])
                tasks.pop(cmd.unit, None)
                dropped.update(removed_tasks)
                for tid in removed_tasks:
                    task_units.pop(tid, None)
                if manual_order is not None and cmd.unit in manual_order:
                    manual_order.remove(cmd.unit)
                run.journal.append(PoolUnitDroppedEvent(node_id=nid, unit=cmd.unit))
                mark_wave_command_done(run.journal.run_dir, cmd.id, applied=True)
            elif isinstance(cmd, WaveRefreshCommand):
                back = load("refresh")
                mark_wave_command_done(
                    run.journal.run_dir,
                    cmd.id,
                    applied=bool(back),
                    reason=None if back else "the intake admits no new unit and none that did not land",
                )
            elif isinstance(cmd, WaveMoveCommand):
                if cmd.unit not in pending or cmd.unit in resume_runs:
                    mark_wave_command_done(
                        run.journal.run_dir, cmd.id, applied=False, reason="unit is not waiting"
                    )
                    return
                cur = waiting_order()
                idx = cur.index(cmd.unit)
                new_idx = max(0, idx - 1) if cmd.direction == "up" else min(len(cur) - 1, idx + 1)
                cur.insert(new_idx, cur.pop(idx))
                manual_order = cur
                run.journal.append(
                    PoolUnitMovedEvent(node_id=nid, unit=cmd.unit, direction=cmd.direction, order=list(cur))
                )
                mark_wave_command_done(run.journal.run_dir, cmd.id, applied=True)

        def load(source: Literal["refresh", "intake"]) -> list[str]:
            """Take in what the intake admits now: units the pool has not held, landed ones with new
            tasks, and ended ones that did not land (`units_to_load`, `units_to_take_back`)."""
            nonlocal kept
            if self.tasks is None:
                return []
            self._read_board_again()
            admitted, _ = select_tasks(self.tasks.list_tasks(), self.rules)
            by_id = {t.id: t for t in admitted}
            formed = {u.id: u.tasks for u in self.rules.units(admitted)}
            released.update(u for u in not_landed if u in stopped and stopped[u] not in by_id)
            if self.workflow.units.by != "task":
                kept = kept_lane_tasks(self.runs_dir)
                for unit_id in self._lanes_to_check([*units, *formed], kept, over_wave=over_wave):
                    if unit_id not in running.values():
                        self._forget_gone_lane(run, nid, unit_id, kept)
            ended = {u: unit_tasks.get(u, [u]) for u in units if u in not_landed}
            # a unit that comes back by itself needs a board change since it ended; "" is no task
            waits = {u: "" for u in stopped if source == "intake" and u not in released}
            if source == "intake":  # the board may still admit what another run completed
                waits.update(dict.fromkeys(overtaken, ""))
            found = units_to_take_back(
                ended,
                formed,
                {t.id: list(t.dependencies) for t in admitted},
                set(wave.landed_tasks),
                stopped={**stopped, **waits},
                kept=kept,
            )
            done = {u for u in landed if u not in not_landed and u not in pending and u not in running.values()}
            if over_wave:
                found |= units_to_load(formed, units, done, {*task_units, *wave.landed_tasks, *dropped})
            added: list[str] = []
            for unit_id, task_ids in found.items():
                try:
                    unit = in_dependency_order([by_id[i] for i in task_ids])
                except ValueError as exc:
                    log.warning("pool '%s' leaves unit %s out: %s", step.step_id, unit_id, exc)
                    continue
                if unit_id in not_landed:
                    old = unit_tasks.get(unit_id, [unit_id])
                    not_landed.remove(unit_id)
                    not_landed_tasks.difference_update(old)
                    for tid in old:
                        task_units.pop(tid, None)
                    self._wave_units_ended[:] = [r for r in self._wave_units_ended if r.unit_id != unit_id]
                stopped.pop(unit_id, None)
                released.discard(unit_id)
                overtaken.discard(unit_id)
                waited.pop(unit_id, None)
                unit_tasks.pop(unit_id, None)
                tids = [t.id for t in unit]
                tasks[unit_id] = unit
                if tids != [unit_id]:
                    unit_tasks[unit_id] = tids
                for tid in tids:
                    task_units[tid] = unit_id
                if unit_id not in units:
                    units.append(unit_id)
                pending.append(unit_id)
                if manual_order is not None and unit_id not in manual_order:
                    manual_order.append(unit_id)
                if state is not None:
                    state.units.pop(unit_id, None)
                    state.write()
                run.journal.append(
                    PoolUnitAddedEvent(
                        node_id=nid,
                        unit=unit_id,
                        unit_tasks=tids if tids != [unit_id] else [],
                        titles=_titles(unit),
                        source=source,
                    )
                )
                added.append(unit_id)
            return added

        stopping = False

        def stop_changed() -> bool:
            return over_wave and state is not None and state.stopping() != stopping

        def read_stop() -> None:
            nonlocal stopping
            if state is not None and stop_changed():
                stopping = not stopping
                run.journal.append(PoolStoppingEvent(node_id=nid, stopping=stopping))
                state.write()

        def has_open_commands(*, due: bool = False) -> bool:
            """Whether a command waits; with `due`, one the pool tries now."""
            try:
                return any(
                    c.node_id == nid and not (due and time.monotonic() < retry_at.get(c.id, 0.0))
                    for c in open_wave_commands(run.journal.run_dir)
                )
            except Exception as exc:  # noqa: BLE001 - the next poll reads the file again
                log.warning("pool '%s' cannot read its wave commands: %s", step.step_id, exc)
                return False

        def load_due() -> bool:
            return (
                live
                and not stopping
                and (check_board or (len(running) < limit and time.monotonic() >= next_load))
            )

        async def wait_for_running(move_stamp: int) -> None:
            while True:
                if has_open_commands(due=True) or stop_changed() or load_due() or moves_stamp(self.runs_dir) != move_stamp:
                    return
                if (hook := _pool_wait_hook.get()) is not None:
                    finished = await hook(running, self.wave_poll_s)
                else:
                    done, _ = await asyncio.wait(
                        running, timeout=self.wave_poll_s, return_when=asyncio.FIRST_COMPLETED
                    )
                    finished = list(done)
                if finished:
                    for job in finished:
                        running.pop(job)
                        returned(job.result())
                    return

        try:
            while pending or running or held or has_open_commands() or load_due():
                apply_commands()
                read_stop()
                for result in list(held.values()):
                    parked(result, again=True)
                if held:
                    if not running:
                        break
                    check_board = False  # a held pool starts no unit; it loads on resume
                    next_load = time.monotonic() + self.intake_poll_s
                    await wait_for_running(moves_stamp(self.runs_dir))
                    continue
                if load_due():
                    try:
                        load("intake")
                    except Exception as exc:  # noqa: BLE001 - the units the pool holds go on
                        log.warning("pool '%s' cannot read the board for new units: %s", step.step_id, exc)
                    check_board = False
                    next_load = time.monotonic() + self.intake_poll_s
                board = self.tasks.list_tasks() if self.tasks is not None and pending else []
                move_stamp = moves_stamp(self.runs_dir)
                moved: set[str] = set()
                if pending:
                    moves = open_moves(self.runs_dir)
                    stale = stale_moves(moves, board) if board else {}
                    running_tids = {t.id for u in running.values() for t in tasks[u]}
                    spent_any = False
                    for tid, reason in stale.items():
                        if tid not in running_tids:
                            spent_any = spend_move(self.runs_dir, tid, reason=reason) or spent_any
                    if spent_any:
                        move_stamp = moves_stamp(self.runs_dir)
                    moved = {tid for tid in moves if tid not in stale}
                waits: dict[str, str] = {}
                waiting_ranked = waiting_order()
                if moved:
                    waiting_ranked = sorted(
                        waiting_ranked,
                        key=lambda u: not (u in moved or any(t.id in moved for t in tasks[u])),
                    )
                resumed_runs = [u for u in pending if u in resume_runs]
                ranked = [
                    *(u for u in resumed_runs if u not in set_aside),
                    *waiting_ranked,
                    *(u for u in resumed_runs if u in set_aside),
                ]
                for unit_id in ranked:
                    if len(running) >= limit:
                        break
                    if stopping and unit_id not in resume_runs:
                        waits[unit_id] = "dop stop: the wave starts no further unit"
                        continue
                    # it may have been removed since; the board is read again with it
                    if self._forget_gone_lane(run, nid, unit_id, kept) and self.tasks is not None:
                        board = self.tasks.list_tasks()
                    unit_moved = unit_id in moved or any(t.id in moved for t in tasks[unit_id])
                    # a unit run that started is continued whatever the start rule says now
                    why, final = (None, False) if unit_id in resume_runs else self._unit_waits(
                        unit_id,
                        tasks,
                        task_units,
                        wave.landed_tasks,
                        not_landed_tasks,
                        kept,
                        board,
                        [t for u in running.values() for t in tasks[u]],
                        moved=unit_moved,
                    )
                    if why is None:
                        pending.remove(unit_id)
                        job = asyncio.ensure_future(
                            self._unit_run(run, nid, step, unit_id, tasks[unit_id], seed, resume=resume_runs.get(unit_id))
                        )
                        running[job] = unit_id
                    elif final:
                        pending.remove(unit_id)
                        end(UnitEnd(unit_id=unit_id, pool=step.step_id, landed=False, status="not_started", error=why))
                    else:
                        waits[unit_id] = why
                if not running:
                    if not aside:  # else what still waits may start once a resume continues them
                        for unit_id in pending:
                            why = waits.get(unit_id, "it cannot start")
                            end(UnitEnd(unit_id=unit_id, pool=step.step_id, landed=False, status="not_started", error=why))
                        pending.clear()
                    if not has_open_commands():
                        break
                    if not has_open_commands(due=True):
                        await asyncio.sleep(self.wave_poll_s)  # a command waits for its next try
                    continue
                await wait_for_running(move_stamp)
        finally:
            for job in running:
                job.cancel()
            if running:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.gather(*running, return_exceptions=True)

        if parked_runs := {**aside, **held}:
            self._wave_units_ended.extend(parked_runs.values())
            raise self._pool_parked(step, parked_runs, pending)
        run.outputs[f"{step.step_id}.landed"] = landed
        run.outputs[f"{step.step_id}.not_landed"] = not_landed
        run.journal.append(PoolEndedEvent(node_id=nid, landed=landed, not_landed=not_landed))

    def _restore_pool(self, run: LiveRun, step: StepSpec, prior: PoolPass) -> None:
        """A pool that ended before the wave run stopped: read its result from the wave journal,
        starting no unit run and journaling nothing."""
        assert run.wave is not None and prior.ended is not None
        for unit_id, ev in prior.unit_ends.items():
            landed_tasks = _ended_landed_tasks(ev, prior.unit_tasks.get(unit_id, [unit_id]))
            self._wave_units_ended.append(
                UnitEnd(
                    unit_id=unit_id,
                    pool=step.step_id,
                    run_id=ev.run_id,
                    landed=ev.landed,
                    status=ev.status,
                    error=self._standing_error(ev),
                    landed_tasks=landed_tasks,
                    met_criteria=dict(ev.met_criteria),
                )
            )
            run.wave.landed_tasks.extend(t for t in landed_tasks if t not in run.wave.landed_tasks)
            run.wave.met_criteria.update(ev.met_criteria)
        for ev in prior.earlier_ends:
            run.wave.landed_tasks.extend(t for t in ev.landed_tasks if t not in run.wave.landed_tasks)
            run.wave.met_criteria.update({t: m for t, m in ev.met_criteria.items() if t not in run.wave.met_criteria})
        run.wave.landed.extend(prior.ended.landed)
        run.outputs[f"{step.step_id}.landed"] = list(prior.ended.landed)
        run.outputs[f"{step.step_id}.not_landed"] = list(prior.ended.not_landed)

    def _standing_error(self, ended: UnitRunEndedEvent) -> str | None:
        """The error of a journaled unit end as it holds now: without the advice to close its unit
        run once that run is closed."""
        if ended.run_id is None or ended.error is None or not ended.error.endswith(_close_advice(ended.run_id)):
            return ended.error
        if EventJournal(self.runs_dir / ended.run_id).reconstruct().status != "closed":
            return ended.error
        return ended.error.removesuffix(_close_advice(ended.run_id))

    def _pool_resume_tasks(
        self, step: StepSpec, units: list[str], prior: PoolPass
    ) -> tuple[dict[str, list[Task]], dict[str, str]]:
        """The tasks of the units of a pool that had started and have not ended, read again from the
        board without the intake (a unit run that started moved its task on), and the units one of
        whose tasks the board no longer holds, with why. A board that cannot answer fails the pool."""
        if self.tasks is None:
            return {i: [Task(id=t, title=t) for t in prior.unit_tasks.get(i, [i])] for i in units}, {}
        tasks: dict[str, list[Task]] = {}
        missing: dict[str, str] = {}
        for unit_id in units:
            if unit_id in prior.unit_ends:
                continue
            found: list[Task] = []
            for task_id in prior.unit_tasks.get(unit_id, [unit_id]):
                try:
                    found.append(self.tasks.get_task(task_id))
                except KeyError as exc:
                    missing[unit_id] = f"not on the board: {exc}"
                    break
                except Exception as exc:
                    raise _FlowFailure(
                        f"pool '{step.step_id}' cannot read task {task_id} from the board: {type(exc).__name__}: {exc}"
                    ) from exc
            else:
                tasks[unit_id] = found
        return tasks, missing

    def _unit_end_from_journal(self, run: LiveRun, step: StepSpec, tasks: list[Task], run_id: str) -> UnitEnd | None:
        """How the unit run `run_id` of the unit of `tasks` ended, read from its own journal, or None
        when the pool decides about it: it is interrupted, or a person closed it and other runs
        completed all its unit had left to do (`unit_run_finish`). Any other unit run a person closed
        counts as not landed, and the task it stopped at gets `failure` (`_stopped_at`)."""
        journal = EventJournal(self.runs_dir / run_id)
        state = journal.reconstruct()
        unit_id = state.only_task or tasks[0].id
        end = UnitEnd(
            unit_id=unit_id,
            pool=step.step_id,
            run_id=run_id,
            landed=False,
            status="failed",
            error=state.error,
            landed_tasks=list(state.landed_tasks),
            met_criteria=dict(state.met_criteria),
        )
        match state.status:
            case "completed":
                # a unit run lands on the wave lane through the land flow, which an ok run ran
                end.status, end.landed = "ok", self.workflow.scheduler.land is not None
                end.landed_tasks = (list(state.landed_tasks) or [t.id for t in tasks]) if end.landed else []
                end.met_criteria = self._met_criteria_of(journal, state, end.landed_tasks)
            case "parked":
                end.status = "parked"
                end.error = state.error or (state.park.reason if state.park is not None else None)
                end.met_criteria = self._met_criteria_of(journal, state, end.landed_tasks)
            case "failed":
                end.met_criteria = self._met_criteria_of(journal, state, end.landed_tasks)
            case "closed":
                finish = unit_run_finish(self.runs_dir, journal, run.journal.read_events())
                if finish.overtaken:
                    return None
                # no `run_completed` names them: what it landed stays on the wave lane
                end.landed_tasks, end.met_criteria = self._landed_by(journal)
                reason = f": {state.closed_reason}" if state.closed_reason else ""
                end.status, end.error = "closed", f"unit run {run_id} was closed{reason}"
                stopped = self._stopped_at(journal, tasks, finish.by)
                if stopped.id not in end.landed_tasks:  # every pass landed: nothing it stopped at
                    self._fail_closed_unit(run, stopped, end)
            case _:
                return None
        return end

    def _met_criteria_of(
        self, journal: EventJournal, state: RunState, landed_tasks: Collection[str]
    ) -> dict[str, MetCriteria]:
        """The met criteria of `landed_tasks` of the unit run of `journal`: its own passes from
        `state`, and the kept-lane mates its landings carried along."""
        wanted = set(landed_tasks)
        met = {t: m for t, m in state.met_criteria.items() if t in wanted}
        if wanted - set(state.passed_tasks):
            carried = carried_to_wave_lane(self.runs_dir, journal)
            for t, m in carried.items():
                if t in wanted and t not in met and (m.ac or m.dod):
                    met[t] = m
        return met

    def _landed_by(self, journal: EventJournal) -> tuple[list[str], dict[str, MetCriteria]]:
        """What the unit run of `journal` brought to the wave lane, with the
        met criteria of the latest pass of each task, read from the journals."""
        landed = landed_on_wave_lane(self.runs_dir, journal)
        own = journal.reconstruct().met_criteria
        carried = carried_to_wave_lane(self.runs_dir, journal)
        met = {t: m for t, m in carried.items() if m.ac or m.dod}
        return landed, met | {t: m for t, m in own.items() if t in landed}

    @staticmethod
    def _stopped_at(journal: EventJournal, tasks: list[Task], completed: Collection[str]) -> Task:
        """The task a closed unit run was working on: the first whose pass did not end ok, else the
        last, of the tasks not in `completed`, those other runs completed."""
        done = set(journal.reconstruct().passed_tasks)
        open_tasks = [t for t in tasks if t.id not in completed] or tasks
        return next((t for t in open_tasks if t.id not in done), open_tasks[-1])

    def _fail_closed_unit(self, run: LiveRun, task: Task, end: UnitEnd) -> None:
        """Apply `failure` to the task of a unit run a person closed; a failed board write is
        journaled and added to the unit's error."""
        if self.tasks is None:
            return
        reason = end.error or "the unit run was closed"
        item = OwedTransition(
            task_id=task.id,
            event="failure",
            note=f"dopflow wave run {run.journal.run_id}: {truncate_tail(reason, 500)}",
            reason=reason,
        )
        if self._configured(item):
            self._wave_owed_closed.append(item)
        # the unit counts as not landed whatever the board says
        end.board_error = self._try_owed(item, task, run.journal, run.outputs, fresh=True, wave=run.wave)

    def _until_s(self, until: int | None) -> int | None:
        """Seconds from now until `until` (epoch seconds), by the router's clock."""
        if until is None:
            return None
        now = self.router.now() if self.router is not None else time.time()
        return max(0, int(until - now))

    def _reset_wait(self, result: UnitEnd, waited_for: int | None) -> int | None:
        """The seconds a pool waits for the reset of the account `result`'s unit run parked on, or
        None when that reset lies beyond `policy.wait_for_reset_up_to_min` (with 0, any reset
        ahead does), is unknown, or is the one the pool already waited for."""
        wait_s = self._until_s(result.parked_until)
        if self.router is None or wait_s is None or result.parked_until is None:
            return None
        if waited_for is not None and result.parked_until <= waited_for:
            return None
        max_wait_s = self.router.spec.policy.wait_for_reset_up_to_min * 60
        return None if wait_s > max_wait_s else wait_s

    def _pool_parked(self, step: StepSpec, parked: dict[str, UnitEnd], pending: list[str]) -> _RunParked:
        """The park of the wave run whose pool has parked unit runs: for quota parks it names
        the account that frees up last and when; for non-quota parks it names each unit's reason."""
        quota = [r for r in parked.values() if r.parked_account is not None or r.parked_until is not None]
        other = [r for r in parked.values() if r.parked_account is None and r.parked_until is None]
        parts: list[str] = []
        account: str | None = None
        until: int | None = None
        if quota:
            last = max(quota, key=lambda r: r.parked_until or 0)
            account, until = last.parked_account, last.parked_until
            when = (
                datetime.fromtimestamp(last.parked_until, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                if last.parked_until is not None
                else "an unknown time"
            )
            named = ", ".join(f"{r.unit_id} (run {r.run_id}, {r.parked_account or 'its account'})" for r in quota)
            parts.append(
                f"unit runs {named} wait for an account limit; "
                f"{last.parked_account or 'the account'} frees up at {when}, beyond policy.wait_for_reset_up_to_min"
            )
        if other:
            named_other = ", ".join(f"{r.unit_id} (run {r.run_id}, {r.error or 'parked'})" for r in other)
            parts.append(
                f"unit runs {named_other} parked; dop resume continues them, "
                "and dop close <run> leaves one out of the wave"
            )
        text = f"pool '{step.step_id}' parked: {'; '.join(parts)}"
        if pending:
            text += f"; units not started: {', '.join(pending)}"
        return _RunParked(text, account=account, until=until)

    def _pool_items(self, run: LiveRun, step: StepSpec) -> list[str]:
        """The task IDs a pool's `items:` names: the wave's units for `wave.units`, else the list of
        task IDs the declared output `items:` names holds, each once, in order."""
        assert run.wave is not None
        items = (step.items or "").strip()
        if items == WAVE_UNITS:
            return run.wave.task_ids()
        if items not in run.outputs:
            raise _FlowFailure(
                f"pool '{step.step_id}' reads its units from items: {items}, which no step delivered; "
                "give the pool a when: that skips it when the step delivering it does not run"
            )
        value = run.outputs[items]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise _FlowFailure(
                f"pool '{step.step_id}' items: {items} is no list of task IDs: {truncate_tail(json.dumps(value), 200)}"
            )
        return list(dict.fromkeys(v.strip() for v in value if v.strip()))

    def _read_board_again(self) -> None:
        """Let the task provider see what changed on the board outside this process."""
        if self.tasks is not None and "can_sync" in self.tasks.capabilities:
            with self._board_lock:
                self.tasks.sync()

    def _pool_tasks(self, step: StepSpec, ids: list[str]) -> tuple[dict[str, list[Task]], list[KeptOut]]:
        """The units a pool starts, by unit ID with the unit's tasks in the order of their passes
        (dependencies first), and each task kept out with the reason. Each task is read again through
        the provider and must pass the intake: the board's state decides, never the output that named
        it. A task the provider does not hold (`KeyError`) stays out; any other provider error fails
        the pool. Units form by `units.by`."""
        if self.tasks is None:
            return {i: [Task(id=i, title=i)] for i in ids}, []
        admitted: list[Task] = []
        kept_out: list[KeptOut] = []
        for task_id in ids:
            try:
                task = self.tasks.get_task(task_id)
            except KeyError as exc:
                kept_out.append(KeptOut(task=task_id, reason=f"not on the board: {exc}"))
                continue
            except Exception as exc:  # the board could not answer, so the pool cannot decide
                raise _FlowFailure(
                    f"pool '{step.step_id}' cannot read task {task_id} from the board: {type(exc).__name__}: {exc}"
                ) from exc
            reason = self.rules.intake(task)
            if reason is None:
                admitted.append(task)
            else:
                kept_out.append(KeptOut(task=task_id, reason=reason))
        by_id = {t.id: t for t in admitted}
        try:
            return {u.id: in_dependency_order([by_id[i] for i in u.tasks]) for u in self.rules.units(admitted)}, kept_out
        except ValueError as exc:
            raise _FlowFailure(f"pool '{step.step_id}' cannot run the tasks of a unit in order: {exc}") from exc

    def _unit_waits(
        self,
        unit_id: str,
        tasks: dict[str, list[Task]],
        task_units: dict[str, str],
        landed_tasks: list[str],
        not_landed_tasks: set[str],
        kept: dict[str, list[str]],
        board: list[Task],
        running: list[Task],
        *,
        moved: bool = False,
    ) -> tuple[str | None, bool]:
        """Why the unit `unit_id` does not start now, and whether it never will (a dependency of one
        of its tasks, in the pool, did not land); `(None, False)` when it starts. A dependency on a
        task of the unit itself is the order of its passes. One on a task that landed on the wave
        lane, in this pool or an earlier one, holds it back no longer; a task of the pool that has
        not landed yet holds it back. A dependency on a task the unit's kept lane holds (a unit mate
        a unit run passed, not on the base yet) counts as met, whatever status the board shows.
        Dependencies outside the wave and paths follow the start rule; with `moved` (`dop move`),
        the path rule against `running` is lifted while dependencies still apply."""
        mine = tasks[unit_id]
        own = {t.id for t in mine}
        outside: list[str] = []
        for task in mine:
            for dep in task.dependencies:
                if dep in own or dep in landed_tasks:
                    continue
                if dep in not_landed_tasks:
                    return f"dependency {dep} did not land on the wave lane", True
                if dep in task_units:
                    return f"dependency {dep} has not landed on the wave lane", False
                outside.append(dep)
        if self.tasks is None:
            return None, False
        outside = [d for d in dict.fromkeys(outside) if d not in kept.get(unit_id, [])]
        merged = mine[0].model_copy(
            update={"dependencies": outside, "paths": [p for t in mine for p in t.paths]}
        )
        return self.rules.start(merged, board, () if moved else running, provider=self.tasks), False

    async def _unit_run(
        self,
        run: LiveRun,
        nid: str,
        step: StepSpec,
        unit_id: str,
        tasks: list[Task],
        seed: dict[str, Any],
        *,
        resume: str | None = None,
        wait_s: int = 0,
    ) -> UnitEnd:
        """One unit run through its tasks' flows and the land flow; how it ended, whatever it
        raised. With `resume`, it waits `wait_s` seconds for an account's reset first and then
        continues the parked unit run `resume` with its sessions."""
        assert run.wave is not None
        if wait_s > 0:
            await self.sleep_fn(float(wait_s))
        # the lane may have been removed while the unit run was held or waited
        if resume is not None:
            kept = kept_lane_tasks(self.runs_dir) if self.workflow.units.by != "task" else {}
            self._forget_gone_lane(run, nid, unit_id, kept)
        started: dict[str, str] = {}
        state = self._wave_state
        # each task's pass walks the pool's flow, or the flow of the arm an experiment picks for it
        task_flows = {t.id: self._unit_flow(step, t) for t in tasks}
        flow = task_flows[tasks[0].id]

        def on_start(run_id: str, lane: str) -> None:
            started["run_id"] = run_id
            run.journal.append(UnitRunStartedEvent(node_id=nid, unit=unit_id, run_id=run_id, lane=lane))
            if state is not None:
                state.units[unit_id] = {"status": "running", "lane": lane, "run_id": run_id, "since": utc_now_iso()}
                state.write()

        link = UnitLink(
            wave=run.wave,
            flow=flow,
            wave_ws=run.ws,
            outputs=dict(seed),
            tasks=[t.id for t in tasks],
            task_flows=task_flows,
            land_per=step.land_per or "unit",
            split=step.split if len(tasks) > 1 else None,
            on_start=on_start,
        )
        try:
            outcome: RunOutcome = await self.run(only_task=unit_id, run_id=resume, unit=link)
        except (asyncio.CancelledError, ResumeConfigChanged):
            raise
        except Exception as exc:  # noqa: BLE001 - one failing unit must not stop its siblings
            run_id = started.get("run_id") or resume
            landed_tasks, met = self._landed_by(EventJournal(self.runs_dir / run_id)) if run_id else ([], {})
            return UnitEnd(
                unit_id=unit_id,
                pool=step.step_id,
                flow=flow,
                run_id=run_id,
                landed=False,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                landed_tasks=landed_tasks,
                met_criteria=met,
            )
        status = (
            "ok"
            if outcome.ok
            else "parked"
            if outcome.task_park is not None
            else "interrupted"
            if outcome.parked
            else "failed"
        )
        return UnitEnd(
            unit_id=unit_id,
            pool=step.step_id,
            flow=flow,
            run_id=outcome.run_id,
            landed=outcome.ok and outcome.landed,
            status=status,
            error=outcome.error,
            board_error=outcome.board_error,
            parked_account=outcome.parked_account,
            parked_until=outcome.parked_until,
            landed_tasks=outcome.landed_tasks,
            met_criteria=outcome.met_criteria,
        )
