"""Soft stops: an operator asks the running wave or scheduler to start no further unit (`dop stop`,
the first Ctrl-C of an attached run). Its running units finish and land.

Requests are journaled append-only in `<runs-dir>/stops.jsonl`, which the running process polls:
`stop_requested`, and `stop_undone` when the operator takes it back. Each names the process by the
pid and start time `scheduler.json` gives, so a request holds for that process only and a later
`dop run` or `dop resume` starts units again.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from dopflow.journal import utc_now_iso

STOPS_FILE = "stops.jsonl"


class StopEvent(BaseModel):
    """A soft stop requested from, or undone for, the process `pid` that started at `started_at`."""

    event: Literal["stop_requested", "stop_undone"] = "stop_requested"
    ts: str = Field(default_factory=utc_now_iso)
    pid: int
    started_at: str


def request_stop(runs_dir: Path, state: dict[str, Any], *, undo: bool = False) -> None:
    """Journal a soft stop, or its undoing, for the process `state` (`scheduler.json`) names."""
    event = StopEvent(
        event="stop_undone" if undo else "stop_requested", pid=state["pid"], started_at=str(state["started_at"])
    )
    runs_dir.mkdir(parents=True, exist_ok=True)
    with (runs_dir / STOPS_FILE).open("a", encoding="utf-8") as fh:
        fh.write(event.model_dump_json() + "\n")


def stop_requested(runs_dir: Path, *, pid: int, started_at: str) -> bool:
    """Whether the last request for the process `pid` started at `started_at` asks it to stop."""
    try:
        raw = (runs_dir / STOPS_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    lines = raw.splitlines()
    if raw and not raw.endswith("\n"):
        lines.pop()  # a torn last line from a write in progress
    for line in reversed(lines):
        event = json.loads(line)
        if event["pid"] == pid and event["started_at"] == started_at:
            return bool(event["event"] == "stop_requested")
    return False
