"""The board transitions of a run's end: what the end owes, how one is written, and how a later
start or resume writes the ones a crash or a failing board left out.

`run_completed` journals what it owes (`board_owed`) before the first of those writes, and each
write journals a `board_transition`. An owed transition without a record of success is missing."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from dopflow.engine.context import _task_context
from dopflow.engine.host import EngineHost
from dopflow.engine.run_state import (
    BoardReplay,
    LiveRun,
    UnitLink,
    WaveInfo,
    met_agent_criteria,
    open_criteria,
)
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    JournalEvent,
    LandedHeldEvent,
    OpenHumanCriteriaEvent,
    OwedTransition,
    RunCompletedEvent,
    RunStartedEvent,
    list_run_journals,
    reconstruct_state,
)
from dopflow.ownership import OwnedElsewhere, run_lock
from dopflow.protocols import Task
from dopflow.rulings import signed
from dopflow.schema import TaskEvent

logger = logging.getLogger(__name__)

_OK_EVENTS = ("success", "landed")


@dataclass
class _Ended:
    """A run that ended and still owes board transitions."""

    journal: EventJournal
    end: int  # the index of its last `run_completed`
    completed: RunCompletedEvent
    missing: list[OwedTransition]


def _last_end(events: list[JournalEvent]) -> int | None:
    """The index of the `run_completed` that ends `events`, or None when the run runs on."""
    for index in range(len(events) - 1, -1, -1):
        if isinstance(events[index], RunCompletedEvent):
            return index
        if isinstance(events[index], RunStartedEvent):
            return None
    return None


def _segment(events: list[JournalEvent], end: int, event: str) -> list[JournalEvent]:
    """The events a record of an owed `event` of the `run_completed` at `end` may sit in: all of
    them for `success` and `landed`, which a pass writes once, else the ones since the run was
    resumed after the end before, whose own writes follow its `run_completed`."""
    if event in _OK_EVENTS:
        return events
    before = next((i for i in range(end - 1, -1, -1) if isinstance(events[i], RunCompletedEvent)), None)
    if before is None:
        return events
    resumed = next((i for i in range(before + 1, end) if isinstance(events[i], RunStartedEvent)), end)
    return events[resumed:]


def _records(events: list[JournalEvent], end: int, owed: OwedTransition) -> list[BoardTransitionEvent]:
    """The `board_transition` events of the owed transition."""
    kinds = _OK_EVENTS if owed.event in _OK_EVENTS else (owed.event,)
    return [
        ev
        for ev in _segment(events, end, owed.event)
        if isinstance(ev, BoardTransitionEvent) and ev.task_id == owed.task_id and ev.task_event in kinds
    ]


def _is_written(events: list[JournalEvent], end: int, owed: OwedTransition) -> bool:
    """Whether the journal settles the owed transition: written, or given up as superseded."""
    if any(ev.ok or ev.superseded for ev in _records(events, end, owed)):
        return True
    return owed.event == "landed" and any(
        isinstance(ev, LandedHeldEvent) and ev.task_id == owed.task_id and ev.error is None for ev in events
    )


def _holds(meta: dict[str, Any], note: str) -> bool:
    """Whether a note or comment of a task's `meta` holds `note`."""
    texts = (text for value in meta.values() for text in (value if isinstance(value, list) else [value]))
    return any(note in text for text in texts if isinstance(text, str))


class BoardWritesMixin(EngineHost):
    """The board transitions a `StepEngine` owes for a run's end, and their reconciliation.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _owed_ok(
        self,
        run: LiveRun,
        task: Task,
        *,
        event: TaskEvent,
        landed: bool,
        residual_error: str,
        unit: UnitLink | None,
    ) -> OwedTransition:
        """What a pass that ended ok owes `task`, with the open human criteria it leaves journaled."""
        journal = run.journal
        checklists = {"ac": task.criteria, "dod": task.dod}
        open_human = [
            f"{kind} #{item.number} {item.text}"
            for kind, items in checklists.items()
            for item in items
            if item.verifier == "human" and not item.checked
        ]
        if open_human and self.tasks is not None and not any(
            isinstance(ev, OpenHumanCriteriaEvent) and ev.task_id == task.id for ev in journal.read_events()
        ):
            journal.append(OpenHumanCriteriaEvent(task_id=task.id, items=open_human))
        assert event in ("success", "landed")
        return OwedTransition(
            task_id=task.id,
            event=event,
            landed=landed,
            on_wave_lane=unit is not None,
            residual_error=residual_error,
            met=met_agent_criteria(task, run.outputs.get("review.criteria"), package=len(run.members) > 1),
        )

    def _owed_left_out(self, journal: EventJournal) -> list[OwedTransition]:
        """The `parked` transitions the split's left-out tasks are owed."""
        return [
            OwedTransition(
                task_id=entry.task,
                event="parked",
                note=f"dopflow run {journal.run_id} left it out of the unit's packages ({entry.kind}): "
                f"{entry.reason[-500:]}",
                reason=entry.reason,
                kind=entry.kind,
            )
            for entry in journal.reconstruct().left_out
        ]

    def _event_of(self, owed: OwedTransition, task: Task) -> TaskEvent:
        """The event `owed` writes for `task`: `success` instead of `landed` while a criterion of
        the task is open."""
        if (
            owed.event == "landed"
            and self.workflow.tasks.transitions.for_event("landed") is not None
            and open_criteria(task, owed.met)
        ):
            return "success"
        return owed.event

    def _configured(self, owed: OwedTransition) -> bool:
        """Whether writing `owed` can write anything under `tasks.transitions`."""
        transitions = self.workflow.tasks.transitions
        return transitions.for_event(owed.event) is not None or (
            owed.event == "landed" and transitions.for_event("success") is not None
        )

    def _try_owed(
        self,
        owed: OwedTransition,
        task: Task,
        journal: EventJournal,
        outputs: dict[str, Any],
        *,
        fresh: bool,
        wave: WaveInfo | None = None,
        replay: BoardReplay | None = None,
    ) -> str | None:
        """Write `owed`; the board error when a write fails, which changes no run's outcome."""
        if self.tasks is None:
            return None
        try:
            if owed.event in _OK_EVENTS and wave is None:
                self._ok_transition(owed, task, journal, outputs, fresh=fresh, replay=replay)
                return None
            ctx = (
                self._context(task, fresh=fresh, outputs=outputs, journal=journal)
                if wave is None
                else self._wave_context(wave, task, journal, outputs)
            )
            if owed.event == "landed":
                self._wave_landed(owed, task, journal, ctx, replay=replay)
            else:
                self._apply_task_transition(
                    owed.event,
                    task,
                    ctx,
                    journal=journal,
                    note=owed.note,
                    reason=owed.reason,
                    kind=owed.kind,
                    findings=owed.findings,
                    replay=replay,
                )
        except Exception as exc:  # noqa: BLE001 - a failing board write leaves the run as it ended
            error = f"board transition {owed.event} failed: {exc}"
            logger.warning("run %s, task %s: %s", journal.run_id, task.id, error)
            return error
        return None

    def _ok_transition(
        self,
        owed: OwedTransition,
        task: Task,
        journal: EventJournal,
        outputs: dict[str, Any],
        *,
        fresh: bool,
        replay: BoardReplay | None,
    ) -> None:
        """What a pass that ended ok writes to the board: the criteria its review met and the
        transition. A pass the journal already holds a transition of (a resumed unit run replays it)
        writes nothing here; `replay` makes up a failed one."""
        assert self.tasks is not None
        if replay is None and any(
            isinstance(ev, BoardTransitionEvent) and ev.task_id == task.id and ev.task_event in _OK_EVENTS
            for ev in journal.read_events()
        ):
            return
        where = " on the wave lane" if owed.on_wave_lane else ""
        note = f"dopflow run {journal.run_id} ok{f', landed{where}' if owed.landed else ''}{owed.residual_error}"
        event = self._event_of(owed, task)
        if event != owed.event:
            note += f"; open criteria: {'; '.join(open_criteria(task, owed.met))}"
        transition = self.workflow.tasks.transitions.for_event(event)
        met = owed.met
        if transition is not None and (met.ac or met.dod) and "can_check_criteria" in self.tasks.capabilities:
            try:
                with self._board_lock:
                    self.tasks.check_criteria(task.id, met.ac, met.dod)
            except Exception as exc:  # noqa: BLE001 - best effort: the board write must not undo an ok run
                note += f"; checking criteria failed: {exc}"
        ctx = self._context(task, fresh=fresh, outputs=outputs, journal=journal)
        self._apply_task_transition(event, task, ctx, journal=journal, note=note, replay=replay)

    def _wave_context(
        self, wave: WaveInfo, task: Task, journal: EventJournal, outputs: dict[str, Any]
    ) -> dict[str, Any]:
        """The template context of a board write the wave makes for `task`: the task's own, since
        the wave run's context has no task."""
        return _task_context(
            task,
            fresh=True,
            outputs=dict(outputs),
            run_dir=journal.run_dir,
            journal=journal,
            modules=self.workflow.modules,
            extra={"wave": wave.context()},
        )

    def _wave_landed(
        self,
        owed: OwedTransition,
        task: Task,
        journal: EventJournal,
        ctx: dict[str, Any],
        *,
        replay: BoardReplay | None,
    ) -> None:
        """`landed` for a task of a wave that landed; a task with an open criterion keeps its status
        and gets a note that names them."""
        assert self.tasks is not None
        open_items = open_criteria(task, owed.met)
        if not open_items:
            self._apply_task_transition(
                "landed", task, ctx, journal=journal, note=f"dopflow wave run {journal.run_id} landed", replay=replay
            )
            return
        # the criteria are task text: none of it may read as a ruling
        note = signed(
            f"dopflow wave run {journal.run_id} landed; open criteria: {'; '.join(open_items)}",
            journal.run_id,
            first=False,
        )
        append_note = getattr(self.tasks, "append_note", None)
        noted = False
        try:
            if replay is not None and _holds(task.meta, note):
                noted = True  # the board holds it already
            elif append_note is not None:
                with self._board_lock:
                    append_note(task.id, note)
                noted = True
            elif "can_comment" in self.tasks.capabilities:
                with self._board_lock:
                    self.tasks.add_comment(task.id, note)
                noted = True
        except Exception as exc:
            journal.append(
                LandedHeldEvent(task_id=task.id, items=open_items, noted=False, error=str(exc) or type(exc).__name__)
            )
            raise
        journal.append(LandedHeldEvent(task_id=task.id, items=open_items, noted=noted))

    # -------------------------------------------------------------- reconciliation

    def reconcile_board(self) -> int:
        """Write the board transitions that ended runs of this workflow owe and no journal records as
        written; returns how many were attempted. A run another process owns is left to it, and no
        failure stops the caller."""
        if self.tasks is None:
            return 0
        try:
            return self._reconcile_board()
        except Exception as exc:  # noqa: BLE001 - the run that starts must not depend on old ones
            logger.warning("cannot reconcile the board with the journals: %s", exc)
            return 0

    def _reconcile_board(self) -> int:
        history: dict[str, list[JournalEvent]] = {}
        ended: list[_Ended] = []
        for journal in list_run_journals(self.runs_dir):
            try:
                events = journal.read_events()
            except Exception as exc:  # noqa: BLE001 - one unreadable journal must not hide the others
                logger.warning("cannot read the journal of run %s: %s", journal.run_id, exc)
                continue
            history[journal.run_id] = events
            if (found := self._ended(journal, events)) is not None:
                ended.append(found)
        if not ended:
            return 0
        self._read_board_again()
        attempted = 0
        # oldest end first: the wave's `landed` follows the `success` of its unit runs
        for run in sorted(ended, key=lambda r: r.completed.ts):
            try:
                with run_lock(self.runs_dir, run.journal.run_id):
                    events = run.journal.read_events()  # its owner may have written since
                    history[run.journal.run_id] = events
                    if (current := self._ended(run.journal, events)) is not None:
                        attempted += self._make_up(current, history)
            except OwnedElsewhere:
                continue
            except Exception as exc:  # noqa: BLE001 - one run must not hide the others
                logger.warning("cannot reconcile run %s: %s", run.journal.run_id, exc)
        return attempted

    def _ended(self, journal: EventJournal, events: list[JournalEvent]) -> _Ended | None:
        """`journal` as an ended run of this workflow with missing transitions, else None."""
        end = _last_end(events)
        if end is None:
            return None
        completed = events[end]
        assert isinstance(completed, RunCompletedEvent)
        missing = [o for o in completed.board_owed if not _is_written(events, end, o)]
        if not missing:
            return None
        started = next((ev for ev in events if isinstance(ev, RunStartedEvent)), None)
        if started is None or started.workflow != self.workflow.name:
            return None
        return _Ended(journal=journal, end=end, completed=completed, missing=missing)

    def _make_up(self, run: _Ended, history: dict[str, list[JournalEvent]]) -> int:
        """Write the missing transitions of `run` that nothing newer overtook."""
        assert self.tasks is not None
        events = history[run.journal.run_id]
        state = reconstruct_state(events)
        wave = (
            WaveInfo(id=run.journal.run_id, units=state.wave_units, unit_tasks=state.wave_unit_tasks or {})
            if state.wave_units is not None
            else None
        )
        owed_from = run.completed.ts
        attempted = 0
        for owed in run.missing:
            records: list[tuple[str, BoardTransitionEvent]] = []
            newer = False
            for found in history.values():
                for ev in found:
                    if isinstance(ev, BoardTransitionEvent) and ev.task_id == owed.task_id and ev.ok:
                        records.append((ev.owed_from or ev.ts, ev))
                    elif isinstance(ev, RunStartedEvent) and ev.ts > owed_from:
                        newer = newer or owed.task_id in (ev.only_task, *(ev.unit_tasks or []))
            if newer or any(at > owed_from for at, _ in records):
                continue  # a later run or transition of the task overtook this one
            try:
                task = self.tasks.get_task(owed.task_id)
            except Exception as exc:  # noqa: BLE001 - the next start tries again
                logger.warning("run %s: cannot read task %s: %s", run.journal.run_id, owed.task_id, exc)
                continue
            replay = BoardReplay(
                owed_from=owed_from,
                applied={step for ev in _records(events, run.end, owed) for step in ev.applied},
                last_status=max(records, key=lambda r: r[0])[1].status if records else None,
            )
            run.journal.listener = self._journal_listener()
            self._try_owed(
                owed, task, run.journal, dict(state.outputs), fresh=False, wave=wave, replay=replay
            )
            history[run.journal.run_id] = events = run.journal.read_events()
            attempted += 1
        return attempted
