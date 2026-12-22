"""Moves: the author lifts the path rule for one waiting unit (`dop move`).

A moved unit starts on the next free lane once the start rule lets it start without counting the
running units, i.e. once its dependencies are met; its paths may overlap a running unit's, so its
landing may conflict and run the resolve flow. Moves are journaled append-only in
`<runs-dir>/moves.jsonl`: `unit_moved` when the author moves a unit, `move_used` when it ends.

A move applies once, to the waiting unit it was made for. It ends when any run of the task starts
(a scheduler's lane or `dop run --only`), or when the board shows the task in another status than
the one it was moved in (finished by hand, blocked, started elsewhere): such a move no longer lifts
the path rule, and the next scheduler that reads the board journals it spent, so reopening the task
later does not revive it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from dopflow.journal import utc_now_iso
from dopflow.protocols import Task
from dopflow.rules import paths_overlap

MOVES_FILE = "moves.jsonl"


class PathOverlap(BaseModel):
    """A path of the moved task (`path`) overlapping a path (`theirs`) of running task `task_id`."""

    task_id: str
    path: str
    theirs: str


class UnitMovedEvent(BaseModel):
    """The author lifted the path rule for a waiting unit; `overlaps` names the running tasks and
    path pairs it overlapped when moved."""

    event: Literal["unit_moved"] = "unit_moved"
    ts: str = Field(default_factory=utc_now_iso)
    task_id: str
    status: str | None = None
    """The task's canonical board status when moved; the move holds while the board shows it."""
    overlaps: list[PathOverlap] = Field(default_factory=list)


class MoveUsedEvent(BaseModel):
    """The move is spent: run `run_id` of the task started, or the task left the status it was
    moved in (`reason`)."""

    event: Literal["move_used"] = "move_used"
    ts: str = Field(default_factory=utc_now_iso)
    task_id: str
    run_id: str | None = None
    reason: str | None = None


MoveEvent = Annotated[UnitMovedEvent | MoveUsedEvent, Field(discriminator="event")]
_ADAPTER: TypeAdapter[MoveEvent] = TypeAdapter(MoveEvent)


def moves_path(runs_dir: Path) -> Path:
    return runs_dir / MOVES_FILE


def read_moves(runs_dir: Path) -> list[UnitMovedEvent | MoveUsedEvent]:
    path = moves_path(runs_dir)
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    events: list[UnitMovedEvent | MoveUsedEvent] = []
    for idx, line in enumerate(lines):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            if idx == len(lines) - 1 and not raw.endswith("\n"):
                break  # a torn last line from a write in progress
            raise
        events.append(_ADAPTER.validate_python(payload))
    return events


def append_move(runs_dir: Path, event: UnitMovedEvent | MoveUsedEvent) -> None:
    runs_dir.mkdir(parents=True, exist_ok=True)
    with moves_path(runs_dir).open("a", encoding="utf-8") as fh:
        fh.write(event.model_dump_json() + "\n")
        fh.flush()


def open_moves(runs_dir: Path) -> dict[str, UnitMovedEvent]:
    """The `unit_moved` event of every task whose move has not ended in the journal."""
    moves: dict[str, UnitMovedEvent] = {}
    for ev in read_moves(runs_dir):
        if isinstance(ev, UnitMovedEvent):
            moves[ev.task_id] = ev
        else:
            moves.pop(ev.task_id, None)
    return moves


def stale_moves(moves: dict[str, UnitMovedEvent], board: Sequence[Task]) -> dict[str, str]:
    """Each open move whose task the board no longer shows in the status it was moved in, with why."""
    by_id = {t.id: t for t in board}
    stale: dict[str, str] = {}
    for tid, ev in moves.items():
        task = by_id.get(tid)
        if task is None:
            stale[tid] = "the board does not list the task"
        elif ev.status is not None and task.status != ev.status:
            stale[tid] = f"the task is {task.status}, moved while {ev.status}"
    return stale


def moved_tasks(runs_dir: Path, board: Sequence[Task] | None = None) -> set[str]:
    """Task ids with an open move; with `board`, only those the board still shows in the status
    they were moved in."""
    moves = open_moves(runs_dir)
    stale = stale_moves(moves, board) if board is not None else {}
    return {tid for tid in moves if tid not in stale}


def spend_move(runs_dir: Path, task_id: str, *, run_id: str | None = None, reason: str | None = None) -> bool:
    """Journals `move_used` for `task_id` when it has an open move; whether it had one."""
    if task_id not in open_moves(runs_dir):
        return False
    append_move(runs_dir, MoveUsedEvent(task_id=task_id, run_id=run_id, reason=reason))
    return True


def moves_stamp(runs_dir: Path) -> int:
    """Size of the moves journal, which grows with every move; 0 when there is none."""
    path = moves_path(runs_dir)
    return path.stat().st_size if path.exists() else 0


def path_overlaps(task: Task, running: Sequence[Task]) -> list[PathOverlap]:
    """Every pair of a path of `task` and an overlapping path of a running task."""
    return [
        PathOverlap(task_id=other.id, path=mine, theirs=theirs)
        for other in running
        if other.id != task.id
        for mine in task.paths
        for theirs in other.paths
        if paths_overlap(mine, theirs)
    ]
