"""The runs directory and the running scheduler, as the PM agent reads them.

A run's state comes from its journal events, what a live wave or scheduler holds from
`dop status --json`, and whether a `dop run` of one task runs it from `run_is_live`. An unfinished
run that no live process runs or waits for is parked: by a gate, an account limit, `dop stop --now`
or the end of its process.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from dopflow.plugin import (
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunParkedEvent,
    read_events,
    run_is_live,
)

RunState = Literal["interrupted", "completed", "failed", "parked", "closed"]
NodeEvent = NodeStartedEvent | NodeWaitingEvent | NodeCompletedEvent | NodeFailedEvent

STATUS_TIMEOUT_S = 60.0


class DopStatusError(RuntimeError):
    """`dop status --json` failed or printed no status object."""


def dop_command(argv: list[str]) -> list[str]:
    """`argv` as it is executed: a `dop` command runs in the dopflow installation the PM agent is
    part of, whatever the `PATH` of its service holds. `-P` keeps the working directory, which is the
    repository, off the module search path."""
    if argv and argv[0] == "dop":
        return [sys.executable, "-P", "-m", "dopflow", *argv[1:]]
    return list(argv)


def query_dop_status(repo: Path, runs_dir: Path) -> dict[str, Any]:
    """The object `dop status --json` prints for `runs_dir`.

    Raises:
        DopStatusError: the command failed or printed something else.
    """
    argv = dop_command(["dop", "status", "--json", "--runs-dir", str(runs_dir)])
    try:
        proc = subprocess.run(
            argv, cwd=repo, capture_output=True, text=True, check=False, timeout=STATUS_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as exc:
        raise DopStatusError(f"dop status timed out after {STATUS_TIMEOUT_S:.0f}s") from exc
    if proc.returncode != 0:
        raise DopStatusError(f"dop status exited {proc.returncode}: {proc.stderr.strip()[-500:]}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DopStatusError(f"dop status printed no JSON object: {exc}") from exc
    if not isinstance(data, dict):
        raise DopStatusError("dop status printed no JSON object")
    return data


@dataclass(frozen=True)
class Scheduling:
    """What the live wave or scheduler holds: `busy` says one runs on the runs directory, `running`
    and `waiting` the unit runs it runs or waits to continue, `wave` its wave run."""

    busy: bool = False
    running: frozenset[str] = field(default_factory=frozenset)
    waiting: frozenset[str] = field(default_factory=frozenset)
    wave: str | None = None

    def holds(self, run_id: str) -> bool:
        return run_id in self.running or run_id in self.waiting or run_id == self.wave

    def without_wave(self, run_id: str) -> Scheduling:
        """The scheduling once the wave run `run_id` ended: it holds neither the runs directory nor
        that run any more, though its process may not have left yet."""
        if self.wave != run_id:
            return replace(self, running=self.running - {run_id})
        return Scheduling()


def scheduling_of(payload: Mapping[str, Any]) -> Scheduling:
    """What a `dop status --json` object says the live process holds; nothing without one."""
    wave = payload.get("wave")
    wave = wave if isinstance(wave, dict) else {}
    if not payload.get("live") and not wave.get("live"):
        return Scheduling()
    units = [u for u in payload.get("units") or [] if isinstance(u, dict)]
    for pool in wave.get("pools") or []:
        units += [u for u in pool.get("units") or [] if isinstance(u, dict)]
    by_status: dict[str, set[str]] = {"running": set(), "waiting": set()}
    for unit in units:
        run_id, status = unit.get("run_id"), str(unit.get("status"))
        if isinstance(run_id, str) and status in by_status:
            by_status[status].add(run_id)
    wave_id = wave.get("run_id") if wave.get("live") else None
    return Scheduling(
        busy=True,
        running=frozenset(by_status["running"]),
        waiting=frozenset(by_status["waiting"] - by_status["running"]),
        wave=str(wave_id) if wave_id else None,
    )


@dataclass(frozen=True)
class RunSummary:
    """One run as its journal events tell it. `last_event` and `last_event_ts` are those of its
    latest activity: a `step_silent` reports the absence of it and is passed over."""

    run_id: str
    state: RunState = "interrupted"
    workflow: str = ""
    workflow_file: Path | None = None
    task_id: str | None = None
    wave_run: str | None = None
    is_wave: bool = False
    started_at: str = ""
    last_event: str = ""
    last_event_ts: str | None = None
    waiting: str | None = None  # why an unfinished run stopped, when its journal says
    resets_at: int | None = None  # the account reset the run waits for, epoch seconds


def node_events(events: Iterable[BaseModel]) -> list[NodeEvent]:
    return [e for e in events if isinstance(e, NodeEvent)]


def summarize_run(run_id: str, events: list[BaseModel]) -> RunSummary:
    """The `RunSummary` of the journal `events`."""
    start: RunStartedEvent | None = None
    first_ts = ""
    state: RunState = "interrupted"
    held: UnitRunParkedEvent | None = None
    for event in events:
        if isinstance(event, RunStartedEvent):
            start, state, held = event, "interrupted", None
            first_ts = first_ts or event.ts
        elif isinstance(event, RunCompletedEvent):
            state = "completed" if event.ok else "parked" if event.park is not None else "failed"
        elif isinstance(event, RunClosedEvent):
            state = "closed"
        elif isinstance(event, UnitRunParkedEvent) and not event.waits:
            held = event
    nodes = node_events(events)
    last = nodes[-1] if nodes else None
    waiting: str | None = None
    resets_at: int | None = None
    if state == "interrupted":
        if isinstance(last, NodeWaitingEvent):
            waiting, resets_at = last.reason, last.resets_at
        elif held is not None:
            waiting = held.reason or (
                f"unit {held.unit} waits for the limit of account {held.account or '?'}"
            )
            resets_at = held.until
    last_any = next(
        (e for e in reversed(events) if getattr(e, "event", None) != "step_silent"), None
    )
    workflow_file = start.workflow_file if start is not None else None
    return RunSummary(
        run_id=run_id,
        state=state,
        workflow=start.workflow if start is not None else "",
        workflow_file=Path(workflow_file.path) if workflow_file is not None else None,
        task_id=start.only_task if start is not None else None,
        wave_run=start.wave_run if start is not None else None,
        is_wave=start is not None and start.wave_units is not None,
        started_at=first_ts,
        last_event=str(getattr(last_any, "event", "")),
        last_event_ts=getattr(last_any, "ts", None),
        waiting=waiting,
        resets_at=resets_at,
    )


class RunScanner:
    """Summaries of every run in a runs directory; a journal is read again only when it changed."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir
        self._cache: dict[str, tuple[tuple[int, int], RunSummary]] = {}
        self._unreadable: dict[str, str] = {}

    def scan(self) -> dict[str, RunSummary]:
        """Every readable run by its id. An unreadable journal is named once on stderr."""
        found: dict[str, RunSummary] = {}
        if not self.runs_dir.is_dir():
            return found
        for run_dir in sorted(self.runs_dir.iterdir()):
            run_id = run_dir.name
            try:
                stat = (run_dir / "events.jsonl").stat()
            except OSError:
                continue
            stamp = (stat.st_mtime_ns, stat.st_size)
            cached = self._cache.get(run_id)
            if cached is None or cached[0] != stamp:
                try:
                    summary = summarize_run(run_id, read_events(self.runs_dir, run_id))
                except Exception as exc:  # noqa: BLE001 - one broken journal must not hide the others
                    if self._unreadable.get(run_id) != str(exc):
                        self._unreadable[run_id] = str(exc)
                        print(f"dopflow-pm: cannot read run {run_id}: {exc}", file=sys.stderr)
                    continue
                cached = self._cache[run_id] = (stamp, summary)
            found[run_id] = cached[1]
        return found


def observe(
    scanner: RunScanner, status_fn: Callable[[], Mapping[str, Any]]
) -> tuple[dict[str, RunSummary], Scheduling]:
    """The runs, and which of them a live process holds: what `status_fn` (`dop status --json`) says
    a wave or scheduler holds, and as running every other unfinished run a process owns. The live
    wave run stays apart from the running unit runs, though its process owns it too.

    A run is read again after its owner was asked for, so one that just ended is not taken for
    parked; one that started meanwhile is left to the next look.
    """
    seen = scanner.scan()
    owned = {
        run.run_id
        for run in seen.values()
        if run.state in ("interrupted", "failed") and run_is_live(scanner.runs_dir, run.run_id)
    }
    runs = {run_id: run for run_id, run in scanner.scan().items() if run_id in seen}
    scheduling = scheduling_of(status_fn())
    owned -= scheduling.waiting
    if scheduling.wave is not None:
        owned.discard(scheduling.wave)
    return runs, replace(scheduling, running=scheduling.running | owned)


def latest_runs(runs: Mapping[str, RunSummary]) -> set[str]:
    """The ids of the runs that no later run of the same task (of the same workflow's waves)
    supersedes."""
    latest: dict[tuple[str, str], RunSummary] = {}
    for run in sorted(runs.values(), key=lambda r: (r.started_at, r.run_id)):
        if run.is_wave:
            key = ("wave", run.workflow)
        else:
            key = ("task", run.task_id or run.run_id)
        latest[key] = run
    return {run.run_id for run in latest.values()}


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None
