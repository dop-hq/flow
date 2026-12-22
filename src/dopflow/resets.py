"""Resets: the operator starts a task's edge round counts from 1 again (`dop reset`).

Resets are journaled append-only in `<runs-dir>/resets.jsonl`: `rounds_reset` when the operator
resets a task, `reset_used` when a new run of that task consumes it. The new run also journals a
`rounds_reset` event in its own `events.jsonl` so the run's journal stays self-contained.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from dopflow.actor import Actor
from dopflow.journal import utc_now_iso

RESETS_FILE = "resets.jsonl"


class TaskResetEvent(BaseModel):
    """The operator reset the edge round counts of `task_id` so the next run counts from 1."""

    event: Literal["rounds_reset"] = "rounds_reset"
    ts: str = Field(default_factory=utc_now_iso)
    task_id: str
    reason: str | None = None
    actor: Actor | None = None


class ResetUsedEvent(BaseModel):
    """The reset for `task_id` was consumed by run `run_id`."""

    event: Literal["reset_used"] = "reset_used"
    ts: str = Field(default_factory=utc_now_iso)
    task_id: str
    run_id: str


ResetEvent = Annotated[TaskResetEvent | ResetUsedEvent, Field(discriminator="event")]
_ADAPTER: TypeAdapter[ResetEvent] = TypeAdapter(ResetEvent)


def resets_path(runs_dir: Path) -> Path:
    return runs_dir / RESETS_FILE


def read_resets(runs_dir: Path) -> list[TaskResetEvent | ResetUsedEvent]:
    path = resets_path(runs_dir)
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8")
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    events: list[TaskResetEvent | ResetUsedEvent] = []
    for idx, line in enumerate(lines):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            if idx == len(lines) - 1 and not raw.endswith("\n"):
                break  # a torn last line from a write in progress
            raise
        events.append(_ADAPTER.validate_python(payload))
    return events


def append_reset(runs_dir: Path, event: TaskResetEvent | ResetUsedEvent) -> None:
    runs_dir.mkdir(parents=True, exist_ok=True)
    with resets_path(runs_dir).open("a", encoding="utf-8") as fh:
        fh.write(event.model_dump_json(exclude_none=True) + "\n")
        fh.flush()


def open_resets(runs_dir: Path) -> dict[str, TaskResetEvent]:
    """The latest unconsumed `rounds_reset` event per task."""
    pending: dict[str, TaskResetEvent] = {}
    for ev in read_resets(runs_dir):
        if isinstance(ev, TaskResetEvent):
            pending[ev.task_id] = ev
        else:
            pending.pop(ev.task_id, None)
    return pending


def spend_reset(runs_dir: Path, task_id: str, *, run_id: str) -> TaskResetEvent | None:
    """Consume an open reset for `task_id` by journaling `reset_used`; returns the reset or None."""
    ev = open_resets(runs_dir).get(task_id)
    if ev is None:
        return None
    append_reset(runs_dir, ResetUsedEvent(task_id=task_id, run_id=run_id))
    return ev
