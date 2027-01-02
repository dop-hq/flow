"""Wave pool commands: operator changes to a running pool (`dop wave add`, `drop`, `move`, `refresh`).

Like `dopflow.moves`, operator commands append to a JSONL file inside the wave run's directory
(`<runs-dir>/<wave-run-id>/wave_commands.jsonl`) that the running pool polls. When the pool
applies a command, it journals the change on the wave run (`pool_unit_added`, `pool_unit_dropped`,
`pool_unit_moved`) and appends `wave_command_done` here so a resumed wave never applies the same
command twice.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from dopflow.journal import EventJournal, utc_now_iso
from dopflow.jsonl import append_line, read_records

WAVE_COMMANDS_FILE = "wave_commands.jsonl"


def _new_cmd_id() -> str:
    return uuid.uuid4().hex[:12]


class WaveAddCommand(BaseModel):
    """Add the unit holding `task_id` (`unit`, with `tasks` in pass order) to pool `node_id`."""

    event: Literal["wave_add"] = "wave_add"
    id: str = Field(default_factory=_new_cmd_id)
    ts: str = Field(default_factory=utc_now_iso)
    node_id: str
    unit: str
    task_id: str
    tasks: list[str] = Field(default_factory=list)


class WaveDropCommand(BaseModel):
    """Drop waiting unit `unit` from pool `node_id`."""

    event: Literal["wave_drop"] = "wave_drop"
    id: str = Field(default_factory=_new_cmd_id)
    ts: str = Field(default_factory=utc_now_iso)
    node_id: str
    unit: str


class WaveMoveCommand(BaseModel):
    """Move waiting unit `unit` one place `up` or `down` in pool `node_id`'s start order."""

    event: Literal["wave_move"] = "wave_move"
    id: str = Field(default_factory=_new_cmd_id)
    ts: str = Field(default_factory=utc_now_iso)
    node_id: str
    unit: str
    direction: Literal["up", "down"]


class WaveCommandDone(BaseModel):
    """The running pool handled command `id` (`applied` is False when skipped, with `reason`)."""

    event: Literal["wave_command_done"] = "wave_command_done"
    id: str
    ts: str = Field(default_factory=utc_now_iso)
    applied: bool = True
    reason: str | None = None


class WaveRefreshCommand(BaseModel):
    """Take into pool `node_id` what the intake admits now: new units, and ended ones that did not land."""

    event: Literal["wave_refresh"] = "wave_refresh"
    id: str = Field(default_factory=_new_cmd_id)
    ts: str = Field(default_factory=utc_now_iso)
    node_id: str


# what a running pool understands, published in `scheduler.json`: a CLI newer than the scheduler
# process must not append a command that process cannot parse. `load` says its `refresh` also takes
# in units the pool has not held
POOL_COMMANDS = ("add", "drop", "move", "refresh", "load", "update")

WaveCommand = WaveAddCommand | WaveDropCommand | WaveMoveCommand | WaveRefreshCommand
WaveCommandEntry = Annotated[
    WaveAddCommand | WaveDropCommand | WaveMoveCommand | WaveRefreshCommand | WaveCommandDone,
    Field(discriminator="event"),
]
_ADAPTER: TypeAdapter[WaveCommandEntry] = TypeAdapter(WaveCommandEntry)


def stopped_task(runs_dir: Path, run_id: str | None, tasks: list[str]) -> str:
    """The task of a unit its unit run `run_id` stopped at: the first whose pass did not end ok.

    A unit run that split its tasks into packages stopped at the first task of the first package whose
    pass did not end ok; a task the split left out is not one it stopped at."""
    passed: list[str] = []
    order = tasks
    if run_id is not None and (journal := EventJournal(runs_dir / run_id)).events_path.is_file():
        state = journal.reconstruct()
        passed = state.passed_tasks
        if state.packages is not None:
            order = [t for package in state.packages for t in package if t in tasks] or tasks
    return next((t for t in order if t not in passed), tasks[-1])


def units_to_take_back(
    ended: dict[str, list[str]],
    formed: dict[str, list[str]],
    dependencies: dict[str, list[str]],
    landed_tasks: set[str],
    *,
    stopped: dict[str, str] | None = None,
    kept: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """The units a refresh takes back, each with the tasks it runs: those of `ended` (the pool's
    units that did not land, with the tasks they held) with a task the intake admits, less every unit
    whose task in `stopped` (the one its unit run stopped at) the intake does not admit, and every
    unit that depends on a task of `ended` which neither landed nor comes back; one on the unit's own
    kept lane (`kept`) does not hold it back. A unit the board still forms under its id takes the
    tasks it has now; one it forms otherwise now (`units.by` changed under a resumed wave) keeps
    those of its own tasks the intake admits. `dependencies` holds every admitted task."""
    open_tasks = {t for tasks in ended.values() for t in tasks} - landed_tasks
    back = {
        u: tasks
        for u, held in ended.items()
        if (tasks := formed.get(u) or [t for t in held if t in dependencies])
        and (stopped is None or u not in stopped or stopped[u] in dependencies)
    }
    while True:
        stuck = open_tasks - {t for tasks in back.values() for t in tasks}
        blocked = [
            u
            for u, tasks in back.items()
            if any(d in stuck and d not in (kept or {}).get(u, []) for t in tasks for d in dependencies.get(t, []))
        ]
        if not blocked:
            return back
        for unit_id in blocked:
            del back[unit_id]


def units_to_load(
    formed: dict[str, list[str]], units: list[str], landed_units: set[str], held: set[str]
) -> dict[str, list[str]]:
    """The units a refresh adds, each with its tasks that are not in `held` (tasks of the pool's
    units, landed or dropped ones): units the pool does not hold, and landed ones that got new
    tasks. New tasks of a unit that waits, runs or stays ended wait for that unit."""
    return {
        u: fresh
        for u, tasks in formed.items()
        if (u not in units or u in landed_units) and (fresh := [t for t in tasks if t not in held])
    }


def wave_commands_path(run_dir: Path) -> Path:
    return run_dir / WAVE_COMMANDS_FILE


def read_wave_commands(run_dir: Path) -> list[WaveCommandEntry]:
    path = wave_commands_path(run_dir)
    if not path.exists():
        return []
    return [_ADAPTER.validate_python(payload) for payload in read_records(path)]


def append_wave_command(run_dir: Path, entry: WaveCommandEntry) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    append_line(wave_commands_path(run_dir), entry.model_dump_json())


def open_wave_commands(run_dir: Path) -> list[WaveCommand]:
    """Commands in `run_dir` that have no `wave_command_done` entry yet, in arrival order."""
    done: set[str] = set()
    commands: list[WaveCommand] = []
    for entry in read_wave_commands(run_dir):
        if isinstance(entry, WaveCommandDone):
            done.add(entry.id)
        else:
            commands.append(entry)
    return [c for c in commands if c.id not in done]


def mark_wave_command_done(
    run_dir: Path, cmd_id: str, *, applied: bool = True, reason: str | None = None
) -> None:
    append_wave_command(run_dir, WaveCommandDone(id=cmd_id, applied=applied, reason=reason))


def wave_commands_stamp(run_dir: Path) -> int:
    """Size of the wave commands file, which grows with every command; 0 when there is none."""
    path = wave_commands_path(run_dir)
    return path.stat().st_size if path.exists() else 0


# `dop wave update` has its own file: the wave run applies it at any step, not only while a pool runs
WAVE_UPDATES_FILE = "wave_updates.jsonl"


class WaveUpdateCommand(BaseModel):
    """Take the policy, the prompt files, or both as they are now into the running wave."""

    event: Literal["wave_update"] = "wave_update"
    id: str = Field(default_factory=_new_cmd_id)
    ts: str = Field(default_factory=utc_now_iso)
    policy: bool = False
    prompts: bool = False


class WaveUpdateDone(BaseModel):
    """The running wave handled update `id`: what changed, or why it took nothing (`reason`)."""

    event: Literal["wave_update_done"] = "wave_update_done"
    id: str
    ts: str = Field(default_factory=utc_now_iso)
    changes: list[str] = Field(default_factory=list)
    reason: str | None = None


_UPDATES: TypeAdapter[WaveUpdateCommand | WaveUpdateDone] = TypeAdapter(
    Annotated[WaveUpdateCommand | WaveUpdateDone, Field(discriminator="event")]
)


def append_wave_update(run_dir: Path, entry: WaveUpdateCommand | WaveUpdateDone) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    append_line(run_dir / WAVE_UPDATES_FILE, entry.model_dump_json())


def read_wave_updates(run_dir: Path) -> list[WaveUpdateCommand | WaveUpdateDone]:
    path = run_dir / WAVE_UPDATES_FILE
    if not path.exists():
        return []
    return [_UPDATES.validate_python(payload) for payload in read_records(path)]


def open_wave_updates(run_dir: Path) -> list[WaveUpdateCommand]:
    """Updates in `run_dir` that have no `wave_update_done` entry yet, in arrival order."""
    entries = read_wave_updates(run_dir)
    done = {e.id for e in entries if isinstance(e, WaveUpdateDone)}
    return [e for e in entries if isinstance(e, WaveUpdateCommand) and e.id not in done]
