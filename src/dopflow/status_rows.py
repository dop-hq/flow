"""`dop status --json` for a console: `status_json` with `rows`, one per unit of the running or latest
wave with its step, times, cost and detail lines, and `summary`, the lines above them; and
`watch_status`, which writes the document again whenever it changes.

Rows hold data a console shows without knowing dopflow: a tone, times in epoch seconds that the
console counts on by itself, and detail lines as text with a tone. No text names an age, so a clock
that moves on changes nothing. Titles, reasons and session lines come from outside dopflow and leave
without control characters. Reads only files under the runs directory and the session logs its
journals name; writes nothing."""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dopflow.harnesses import harness_log_decoder
from dopflow.journal import (
    STATE_FILE,
    EdgeTakenEvent,
    EventJournal,
    JournalEvent,
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeRecord,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunStartedEvent,
    RunState,
    _compact_tokens,
    cost_parts,
    current_record,
    format_duration,
    list_run_journals,
    members_now,
    members_text,
    node_key,
    read_state,
    scheduler_alive,
    step_cost_text,
)
from dopflow.outputs import is_findings_key, verdict_text
from dopflow.scheduler import status_json
from dopflow.session_view import clean
from dopflow.status_view import (
    _account_reset_until,
    _last_session_line,
    _load_run_state_with_live,
    _local_clock,
    _runner_text,
)
from dopflow.tail import LineDecoder, session_log_path

Line = Any  # a string, `{"text", "tone"}`, or a list of both that make up one line

SILENT_SECONDS = 600  # a session that logged nothing for this long is worth a look
SLOW_FACTOR = 2  # a step that takes longer than this many times its median is worth a look
SLOW_FLOOR_SECONDS = 60  # below it no step counts as slow, whatever its median
IDLE_SECONDS = 30  # a gap between two steps longer than this is a wait
GREEN_RUNS = 10  # how many of a step's last green runs make its median
GREEN_RUNS_MIN = 3
ERROR_LINES = 20
HISTORY_ERROR_LINES = 200  # of one failed step in the history, from its end
WATCH_SECONDS = 1.0
REREAD_SECONDS = 30.0  # a row turns slow or silent without any file changing
READ_TRIES = 5

# what needs a person, what runs, what waits, what is over
_RANK = {"failed": 0, "parked": 0, "interrupted": 0, "not_started": 0, "running": 1, "waiting": 2}
_TONES = {"failed": "bad", "parked": "warn", "interrupted": "warn", "not_started": "warn", "running": "live"}
_TONES |= {"waiting": "dim", "closed": "dim", "ok": "good", "completed": "good"}
_MARKS = {"completed": ("✓", "good"), "failed": ("✗", "bad"), "waiting": ("⏸", "warn"), "running": ("●", "live")}
_MARKS |= {"stopped": ("■", "warn")}


def _printable(value: Any) -> Any:
    """`value` with every string in it free of terminal escapes and control characters."""
    if isinstance(value, str):
        return clean(value).encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [_printable(v) for v in value]
    if isinstance(value, dict):
        return {k: _printable(v) for k, v in value.items()}
    return value


def _flat(text: str | None) -> str | None:
    """`text` on one line."""
    return " ".join(text.split()) if text else None


def _epoch(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except ValueError:
        return None


def _clock(at: float) -> str:
    return datetime.fromtimestamp(at, tz=UTC).astimezone().strftime("%H:%M")


def _cost(known: float | None, estimated: float | None) -> str | None:
    """The recorded cost and, apart from it, the estimated one marked as such."""
    parts = [f"${known:.2f}"] if known is not None else []
    if estimated is not None:
        parts.append(f"~${estimated:.2f} est.")
    return " + ".join(parts) or None


@dataclass
class _Attempt:
    """One start of a step in a unit run and how it ended; `round` counts how often the flow came to the step."""

    key: str
    flow: str
    step: str
    task: str | None
    round: int
    began: float | None
    by: str  # the model of an agent step, `script` for a command, else the type of the step
    status: str = "running"
    seconds: float | None = None
    cost: float | None = None
    cost_estimated: float | None = None
    said: str | None = None  # its verdict and findings, or why it waits
    findings: int | None = None  # None for a step without a findings output
    error: str | None = None

    @property
    def name(self) -> str:
        return f"{self.step} ↻{self.round}" if self.round > 1 else self.step


def _attempts(events: list[JournalEvent]) -> list[_Attempt]:
    """Every start of every step in journal order.

    A round begins when the step starts again after it completed or sent the flow back itself. A
    start after an error, a wait or a resume continues the round it was in."""
    found: list[_Attempt] = []
    last: dict[str, _Attempt] = {}
    left: set[str] = set()
    for ev in events:
        if isinstance(ev, NodeStartedEvent):
            key = node_key(ev.node_id, ev.task_id)
            before = last.get(key)
            if before is not None and before.status == "running":
                before.status = "stopped"  # started again without an end: the process went away
            turn = 1 if before is None else before.round + (key in left)
            left.discard(key)
            by = _by(ev.node_type, ev.harness, ev.model)
            last[key] = _Attempt(key, ev.flow, ev.step_id, ev.task_id, turn, _epoch(ev.ts), by)
            found.append(last[key])
        elif isinstance(ev, NodeCancelledEvent):
            if (at := last.get(node_key(ev.node_id, ev.task_id))) is not None:
                at.cost, at.cost_estimated = cost_parts(ev)
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent | EdgeTakenEvent):
            key = node_key(ev.node_id, ev.task_id)
            if isinstance(ev, NodeCompletedEvent | EdgeTakenEvent):
                left.add(key)
            if isinstance(ev, EdgeTakenEvent) or (at := last.get(key)) is None:
                continue
            end = _epoch(ev.ts)
            at.seconds = end - at.began if end is not None and at.began is not None else None
            at.cost, at.cost_estimated = cost_parts(ev)
            if isinstance(ev, NodeCompletedEvent):
                at.status, at.findings = "completed", _findings(ev.outputs)
                at.said = _result(verdict_text(ev.outputs), at.findings)
            elif isinstance(ev, NodeFailedEvent):
                at.status, at.error = "failed", ev.error
            else:
                at.status, at.said = "waiting", _flat(ev.reason)
    return found


def _worded(decode: LineDecoder | None) -> LineDecoder:
    """`decode`, or the raw line of a harness without a decoder, but nothing for an event that stays JSON."""

    def words(line: str) -> str | None:
        text = decode(line) if decode is not None else line
        return None if text is None or text.lstrip().startswith("{") else text

    return words


def _full_lines(text: str) -> list[str]:
    return [ln for ln in clean(text).split("\n") if ln.strip()]


def _by(node_type: str, harness: str | None, model: str | None) -> str:
    """Who does a step, in one word: the model of an agent, `script` for a command, else the step's type."""
    if node_type == "exec":
        return "script"
    return model or harness or node_type


def _findings(outputs: dict[str, Any]) -> int | None:
    """How many findings a step left, over its findings outputs; None without such an output."""
    found = [len(v) for k, v in outputs.items() if is_findings_key(k) and isinstance(v, list)]
    return sum(found) if found else None


def _result(verdict: str | None, findings: int | None) -> str | None:
    """What a completed step came to: `pass · 3 findings`, `clean`; None when it says neither."""
    left = None if findings is None else f"{findings} finding{'' if findings == 1 else 's'}" if findings else "clean"
    return " · ".join(t for t in (verdict, left) if t) or None


class _StepTimes:
    """How long a step of a workflow usually takes, from the journals of its last green runs."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = runs_dir
        self.journals: dict[str, EventJournal] = {}  # each keeps the events it has read

    def usual(self, workflow: str, node_id: str) -> tuple[float, float] | None:
        """The median and the longest seconds of the step's last `GREEN_RUNS` green runs; None below
        `GREEN_RUNS_MIN`."""
        took: list[float] = []
        for found in reversed(list_run_journals(self.runs_dir)):
            if len(took) >= GREEN_RUNS:
                break
            events = self.journals.setdefault(found.run_id, found).journaled()
            if not any(isinstance(ev, RunStartedEvent) and ev.workflow == workflow for ev in events[:5]):
                continue
            took += reversed(self._green(events, node_id))
        took = took[:GREEN_RUNS]
        return (statistics.median(took), max(took)) if len(took) >= GREEN_RUNS_MIN else None

    @staticmethod
    def _green(events: list[JournalEvent], node_id: str) -> list[float]:
        """The seconds of the step's completed runs; a command that left findings is a red gate, which
        may have ended at its first line."""
        began: dict[str | None, float | None] = {}
        script = False
        took: list[float] = []
        for ev in events:
            if isinstance(ev, NodeStartedEvent) and ev.node_id == node_id:
                began[ev.task_id] = _epoch(ev.ts)
                script = ev.node_type == "exec"
            elif isinstance(ev, NodeCompletedEvent) and ev.node_id == node_id:
                start, end = began.pop(ev.task_id, None), _epoch(ev.ts)
                if start is not None and end is not None and not (script and _findings(ev.outputs)):
                    took.append(end - start)
        return took


class StatusReader:
    """Reads the status document of a runs directory, again and again for `--watch`."""

    def __init__(self, runs_dir: Path, *, decoder_for: Callable[[str], LineDecoder | None] | None = None) -> None:
        self.runs_dir = runs_dir
        self.logs: list[Path] = []  # the session logs the last document read
        self._times = _StepTimes(runs_dir)
        self._decoders: dict[str, LineDecoder | None] = {}
        self._decoder_for = decoder_for or harness_log_decoder

    def _decoder(self, harness: str) -> LineDecoder | None:
        if harness not in self._decoders:
            self._decoders[harness] = _worded(self._decoder_for(harness))
        return self._decoders[harness]

    def stamp(self) -> tuple[Any, ...]:
        """Changes with every write to a journal, to `scheduler.json` or to a session log the last
        document read, and when the scheduler's process ends."""
        paths = [self.runs_dir / STATE_FILE, *self.logs]
        if self.runs_dir.is_dir():
            paths += [p / "events.jsonl" for p in self.runs_dir.iterdir()]
        stats = []
        for path in paths:
            try:
                st = path.stat()
            except OSError:
                continue
            stats.append((str(path), st.st_size, st.st_mtime_ns))
        sched = read_state(self.runs_dir)
        return (sorted(stats), sched is not None and scheduler_alive(sched))

    def read(self, now: float) -> dict[str, Any]:
        """`status_json` with `rows` and `summary`."""
        doc = status_json(self.runs_dir)
        self.logs = []
        wave = doc.get("wave")
        states: list[RunState] = []
        rows = self._wave_rows(doc, wave, states, now) if wave else self._unit_rows(doc, states, now)
        accounts = self._account_lines(doc["accounts"], states, now)
        for row in rows:
            row["accounts"] = accounts
        # stable: units of one rank keep their start order, and the unit that landed last comes first
        rows.sort(key=lambda r: (rank := _RANK.get(r["status"], 3), -(r["ended"] or 0) if rank == 3 else 0))
        summary = self._summary(doc, rows, states, now)
        found: dict[str, Any] = _printable({**doc, "summary": summary, "rows": rows})
        return found

    # ------------------------------------------------------------------ rows

    def _wave_rows(
        self, doc: dict[str, Any], wave: dict[str, Any], states: list[RunState], now: float
    ) -> list[dict[str, Any]]:
        live = bool(wave["live"])
        errors = {u["id"]: u["error"] for u in doc["units"]} if live else {}
        units: dict[str, dict[str, Any]] = {}
        for pool in wave["pools"]:
            for unit in pool["units"]:
                place = pool["waiting"].index(unit["id"]) + 1 if unit["id"] in pool["waiting"] else None
                units[unit["id"]] = {**unit, "place": place, "error": unit["error"] or errors.get(unit["id"])}
        lands = self._landing(units) if live else None
        rows = [self._row(unit, states, now, live=live, lands=lands) for unit in units.values()]
        return self._own_step(wave, states, now) + rows

    def _landing(self, units: dict[str, dict[str, Any]]) -> str | None:
        """The unit that lands now: units of a wave land one after the other."""
        flow = (read_state(self.runs_dir) or {}).get("land")
        for uid, unit in units.items():
            if flow and unit.get("run_id") and unit["status"] == "running":
                attempts = _attempts(EventJournal(self.runs_dir / unit["run_id"]).read_events())
                # a repair on the way runs in a flow of its own, so any step of the task in the land flow counts
                if attempts and any(at.flow == flow and at.task == attempts[-1].task for at in attempts):
                    return uid
        return None

    def _own_step(self, wave: dict[str, Any], states: list[RunState], now: float) -> list[dict[str, Any]]:
        """The row of the wave's own step outside its pools, while it runs or where the wave ended;
        none while a pool runs its units or when the wave went well."""
        last = wave["steps"][-1] if wave["steps"] else {"kind": None, "status": None}
        own = last["kind"] == "step"
        status = wave["status"]
        if wave["live"]:
            own = own and last["status"] in {"running", "waiting"}
            status = last["status"] if own else status
        unit = {
            "id": "wave",
            "title": wave["workflow"],
            "tasks": [],
            "status": status,
            "lane": f"wave-{wave['run_id']}",
            "run_id": wave["run_id"],
        }
        # built in any case: the wave's own steps count in its cost and tokens
        row = self._row(unit, states, now, live=bool(wave["live"]))
        return [row] if own and status not in {"completed", "closed"} else []

    def _unit_rows(self, doc: dict[str, Any], states: list[RunState], now: float) -> list[dict[str, Any]]:
        """The rows of a scheduler without a wave, or of the latest run."""
        units = [{**u, "tasks": [{"id": u["id"], "title": u["title"]}]} for u in doc["units"]]
        units += [
            {**w, "tasks": [{"id": w["id"], "title": w["title"]}], "status": "waiting", "place": n}
            for n, w in enumerate(doc["waiting"], 1)
        ]
        return [self._row(unit, states, now, live=bool(doc["live"])) for unit in units]

    def _row(
        self, unit: dict[str, Any], states: list[RunState], now: float, *, live: bool, lands: str | None = None
    ) -> dict[str, Any]:
        run_id, status = unit.get("run_id"), str(unit["status"])
        run_dir = self.runs_dir / run_id if run_id else None
        state, events = RunState(), list[JournalEvent]()
        if run_dir is not None and (run_dir / "events.jsonl").is_file():
            state, events = _load_run_state_with_live(run_dir), EventJournal(run_dir).read_events()
            states.append(state)
        if not live and run_id and status in {"running", "waiting"}:
            status = "interrupted"  # its journal has no end and no process runs it
        going = status in {"running", "waiting"}
        rec = current_record(state) if status not in {"ok", "completed"} else None
        attempts = _attempts(events)
        latest = {at.key: at for at in attempts}
        at = latest.get(node_key(rec.node_id, rec.task_id)) if rec is not None else None
        if rec is not None and at is not None and at.status == "running":
            at.cost, at.cost_estimated = rec.cost_usd, rec.cost_usd_estimated  # of the session so far
        activity = self._activity(run_dir, rec) if status == "running" and run_dir is not None else None
        slow = self._attention(state, rec, activity, now) if status == "running" and rec is not None else None
        members = members_now(state) if going else []
        why = members_text(members) or self._why(unit, state, rec, status, now)
        step = at.name if at is not None else rec.step_id if rec is not None else None
        since = _epoch(rec.started_at) if rec is not None else None
        between = status == "running" and rec is not None and rec.status == "completed"
        done = attempts[-1] if between and attempts else None
        if done is not None and done.began is not None and done.seconds is not None:
            step, since = f"{done.name} ✓", int(done.began + done.seconds)  # between two steps
            if lands not in {None, unit["id"]} and now - since > IDLE_SECONDS:
                why = f"no step runs since {_clock(since)}, probably until {lands} has landed"
        ended = None if going or not events else _epoch(state.finished_at or events[-1].ts)
        return {
            "id": unit["id"],
            "title": _flat(unit.get("title")),
            "tasks": [t["id"] for t in unit["tasks"]],
            "status": status,
            "tone": "warn" if slow else _TONES.get(status, "dim"),
            "run_id": run_id,
            "lane": unit.get("lane") if run_id else None,
            "worktree": state.worktree,
            "step": step,
            "attempt": rec.attempt if rec is not None else None,
            "runner": _runner_text(rec) if rec is not None and rec.status != "completed" else None,
            "started": _epoch(state.started_at),
            "step_started": since,
            "ended": ended,
            "last_activity": activity,
            "cost_usd": round(state.total_cost_usd, 2) if state.has_known_cost else None,
            "cost_usd_estimated": round(state.total_cost_usd_estimated, 2) if state.has_estimated_cost else None,
            "place": unit.get("place"),
            "note": _flat(slow or why),
            "detail": self._total(state, ended)
            + self._detail(unit, rec, step, attempts, run_dir, activity, slow, why, status),
        }

    def _activity(self, run_dir: Path, rec: NodeRecord | None) -> int | None:
        """When the running agent session last wrote its log, in epoch seconds."""
        if rec is None or rec.node_type != "agent" or not rec.log_path:
            return None
        log = session_log_path(run_dir, rec.log_path)
        self.logs.append(log)
        try:
            return int(log.stat().st_mtime)
        except OSError:
            return None

    def _attention(self, state: RunState, rec: NodeRecord, activity: int | None, now: float) -> str | None:
        """Why the running step is worth a look: far beyond its usual time, or a silent session."""
        began = _epoch(rec.started_at)
        if began is None or rec.status != "running":
            return None
        if now - began > SLOW_FLOOR_SECONDS:
            usual = self._times.usual(state.workflow, rec.node_id)
            if usual is not None and now - began > max(SLOW_FACTOR * usual[0], usual[1]):
                return f"{rec.step_id} runs since {_clock(began)}, usually {format_duration(int(usual[0] * 1000))}"
        if rec.node_type == "agent" and now - (quiet := activity or began) > SILENT_SECONDS:
            return f"session silent since {_clock(quiet)}"
        return None

    @staticmethod
    def _why(unit: dict[str, Any], state: RunState, rec: NodeRecord | None, status: str, now: float) -> str | None:
        """Why the unit failed, parked or waits."""
        if status in {"running", "ok", "completed"}:
            return None
        if state.park is not None and status == "parked":
            return f"{state.park.kind}: {state.park.reason}"
        if unit.get("run_id") is None and status == "waiting":
            return unit.get("reason") or f"number {unit['place']} in the start order"
        if rec is not None and rec.status == "waiting" and rec.waiting_reason:
            until = f" · resets {_local_clock(rec.resets_at, now)}" if rec.resets_at else ""
            return f"{rec.waiting_reason}{until}"
        return unit.get("error") or state.error or state.closed_reason

    # ------------------------------------------------------------------ detail

    @staticmethod
    def _total(state: RunState, ended: float | None) -> list[Line]:
        """How long the unit run took, or since when it runs, and what it cost."""
        began = _epoch(state.started_at)
        if began is None:
            return []
        time_text = f"since {_clock(began)}" if ended is None else format_duration(int((ended - began) * 1000))
        known = state.total_cost_usd if state.has_known_cost else None
        cost = _cost(known, state.total_cost_usd_estimated if state.has_estimated_cost else None)
        return [" · ".join(t for t in (time_text, cost) if t)]

    def _detail(
        self,
        unit: dict[str, Any],
        rec: NodeRecord | None,
        step: str | None,
        attempts: list[_Attempt],
        run_dir: Path | None,
        activity: int | None,
        slow: str | None,
        why: str | None,
        status: str,
    ) -> list[Line]:
        tasks = unit["tasks"]
        lines: list[Line] = []
        if len(tasks) > 1:
            lines += [[f"{t['id']}  ", _flat(t["title"]) or ""] for t in tasks]
        began = _epoch(rec.started_at) if rec is not None else None
        if rec is not None and began is not None and {rec.status, status} <= {"running", "waiting"}:
            by = _by(rec.node_type, rec.harness, rec.model)
            lines.append([{"text": step or rec.step_id, "tone": "live"}, f" · {by} · since {_clock(began)}"])
        if slow:
            lines.append({"text": slow, "tone": "warn"})
        if activity is not None and run_dir is not None:
            said = _flat(_last_session_line(run_dir, rec, self._decoder)) or ""
            lines.append([{"text": f"last activity {_clock(activity)}  ", "tone": "dim"}, said])
        if why:
            tone = _TONES.get(status, "dim")
            text = _full_lines(why)
            lines += [{"text": ln, "tone": tone} for ln in text[:ERROR_LINES]]
            if len(text) > ERROR_LINES:
                lines.append({"text": f"… {len(text) - ERROR_LINES} more lines", "tone": "dim"})
        if unit.get("run_id"):
            lines.append({"text": f"run {unit['run_id']}", "tone": "dim"})
        return lines + self._history(attempts, status, why)

    @staticmethod
    def _history(attempts: list[_Attempt], status: str, why: str | None) -> list[Line]:
        """Every step of the run, the latest first, with its start, how long it took, what it cost, who
        did it and what it came to, a failed one with its error below it unless `why` just said it
        whole; a unit of several tasks has them under each task. A command that went well is dim, so
        that the agents and what went wrong stand out."""
        above = _full_lines(why or "")
        by_task: dict[str | None, list[_Attempt]] = {}
        for at in reversed(attempts):
            by_task.setdefault(at.task, []).append(at)
        times = {id(at): format_duration(int(at.seconds * 1000)) for at in attempts if at.seconds is not None}
        costs = {id(at): step_cost_text(at.cost, at.cost_estimated) for at in attempts}
        wide = max((len(at.name) for at in attempts), default=0)
        wide_time = max((len(took) for took in times.values()), default=0)
        wide_cost = max((len(cost) for cost in costs.values()), default=0)
        wide_by = max((len(at.by) for at in attempts), default=0)
        lines: list[Line] = []
        for task, steps in by_task.items():
            lines.append("")
            if len(by_task) > 1:
                lines.append({"text": task or "unit", "tone": "live"})
            for at in steps:
                over = at.status == "running" and status != "running"  # its journal has no end
                mark, tone = _MARKS["stopped" if over else at.status]
                paid = f"{costs[id(at)]:>{wide_cost}}  " if wide_cost else ""
                when = f"{_clock(at.began) if at.began else '':<5}  {times.get(id(at), ''):>{wide_time}}"
                about = f"  {when}  {paid}{at.by:<{wide_by}}  {at.said or ''}"
                quiet = at.by == "script" and at.status == "completed" and not at.findings
                name = {"text": f"{mark} {at.name:<{wide}}", "tone": "dim" if quiet else tone}
                lines.append([name, {"text": about.rstrip(), "tone": "dim"} if quiet else about.rstrip()])
                error = _full_lines(at.error or "")
                if error == above and len(above) <= ERROR_LINES:
                    continue
                if len(error) > HISTORY_ERROR_LINES:
                    before = f"… {len(error) - HISTORY_ERROR_LINES} lines before these stand in the step's log"
                    error = [before, *error[-HISTORY_ERROR_LINES:]]
                lines += [{"text": f"    {ln}", "tone": "dim"} for ln in error]
        return lines

    # ------------------------------------------------------------------ accounts and summary

    def _account_lines(self, accounts: list[dict[str, Any]], states: list[RunState], now: float) -> list[Line]:
        lines: list[Line] = []
        for acc in accounts:
            limit = f"/{acc['max_concurrent']}" if acc.get("max_concurrent") else ""
            lines.append(f"{acc['name']}  {acc.get('active') or 0}{limit} sessions")
            for label, window in (("5h", "five_hour"), ("7d", "seven_day")):
                used, stop = acc.get(f"{window}_util"), acc.get(f"stop_{window}")
                resets = acc.get(f"{window}_resets_at")
                until = f" until {_local_clock(resets, now)}" if resets and resets > now else ""
                if used is None:
                    lines.append({"text": f"  {label}  {'░' * 10}  unknown", "tone": "dim"})
                    continue
                full = min(10, max(0, round(used * 10)))
                near = stop is not None and used >= stop * 0.75
                tone = "bad" if stop is not None and used >= stop else "warn" if near else "good"
                limit = f"/{round(stop * 100)}" if stop is not None else ""
                bar = {"text": "█" * full, "tone": tone}
                lines.append([f"  {label} ", bar, "░" * (10 - full), f" {round(used * 100)}{limit}%{until}"])
            if acc.get("blocked"):
                lines.append({"text": f"  blocked: {_flat(acc.get('reason')) or 'no reason given'}", "tone": "bad"})
            if acc.get("usage_note"):
                lines.append({"text": f"  {_flat(acc['usage_note'])}", "tone": "dim"})
        if not accounts:
            lines.append({"text": "no scheduler runs, so no account state", "tone": "dim"})
        used_tokens = [st.total_usage for st in states if st.has_usage]
        read, written = sum(u.input for u in used_tokens), sum(u.output for u in used_tokens)
        cached, stored = sum(u.cache_read for u in used_tokens), sum(u.cache_write for u in used_tokens)
        lines.append("")
        lines.append(f"tokens  read {_compact_tokens(read)} · written {_compact_tokens(written)}")
        lines.append(f"cache   read {_compact_tokens(cached)} · written {_compact_tokens(stored)}")
        return lines

    def _summary(
        self, doc: dict[str, Any], rows: list[dict[str, Any]], states: list[RunState], now: float
    ) -> list[str]:
        if not doc["workflow"]:
            return ["no runs"]
        wave, live = doc.get("wave"), bool(doc["live"])
        units = [r for r in rows if not (wave and r["id"] == "wave")]
        count = {s: sum(1 for r in units if r["status"] == s) for s in ("failed", "parked", "running", "waiting")}
        done = sum(1 for r in units if r["status"] in {"ok", "completed"})
        parts = [str(doc["workflow"])]
        if not live:
            ended = _epoch(doc["stopped_at"] if not wave else None) or max((r["ended"] or 0 for r in rows), default=0)
            parts.append(f"{wave['status'] if wave else 'not running'}" + (f" since {_clock(ended)}" if ended else ""))
        parts.append(f"{done}/{len(units)} {'landed' if wave else 'done'}")
        parts += [f"{count[s]} {s}" for s in ("failed", "parked") if count[s]]
        if live:
            in_use = sum(1 for r in units if r["status"] in {"running", "waiting"} and r["run_id"])
            lanes = (read_state(self.runs_dir) or {}).get("lanes")
            parts.append(f"{in_use} of {lanes} lanes" if lanes else f"{in_use} lanes")
            parts.append(f"{sum(1 for r in units if r['status'] == 'waiting' and not r['run_id'])} waiting")
        known = [st.total_cost_usd for st in states if st.has_known_cost]
        estimated = [st.total_cost_usd_estimated for st in states if st.has_estimated_cost]
        if cost := _cost(sum(known) if known else None, sum(estimated) if estimated else None):
            parts.append(cost)
        quota = []
        for acc in doc["accounts"]:
            if acc.get("blocked"):
                until = _account_reset_until(acc, updated_at=_epoch(doc["updated_at"]), now=now)
                quota.append(f"{acc['name']} blocked" + (f" until {_local_clock(until, now)}" if until else ""))
            elif acc.get("active"):
                used = [
                    f"{label} {round(util * 100)}%"
                    for label, key in (("5h", "five_hour_util"), ("7d", "seven_day_util"))
                    if (util := acc.get(key)) is not None
                ]
                quota.append(" ".join([str(acc["name"]), *used]))
        return [" · ".join(parts), *([" · ".join(quota)] if quota else [])]


def status_document(
    runs_dir: Path, *, now: float | None = None, decoder_for: Callable[[str], LineDecoder | None] | None = None
) -> dict[str, Any]:
    """`status_json` of `runs_dir` with `rows` and `summary`, once."""
    return StatusReader(runs_dir, decoder_for=decoder_for).read(time.time() if now is None else now)


def _told(doc: dict[str, Any]) -> dict[str, Any]:
    """What `doc` says apart from clocks: when the scheduler wrote its file, and countdowns."""
    accounts = [{k: v for k, v in acc.items() if k != "wait_seconds"} for acc in doc["accounts"]]
    return {**{k: v for k, v in doc.items() if k != "updated_at"}, "accounts": accounts}


def watch_status(
    runs_dir: Path,
    write: Callable[[str], object],
    *,
    closed: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> None:
    """Write the status document of `runs_dir` as one JSON line, at once and after each change, until
    `closed()` is true: across the end of a wave and into the next one.

    A document that cannot be read, such as one whose run is being removed, is read again on the next
    look; after `READ_TRIES` failures in a row the error is raised."""
    reader = StatusReader(runs_dir)
    told: dict[str, Any] | None = None
    stamp: tuple[Any, ...] | None = None
    read_at = 0.0
    failures = 0
    while not closed():
        now = clock()
        # taken before the read, so what is written while it reads is read on the next look
        seen = reader.stamp()
        if seen != stamp or now - read_at >= REREAD_SECONDS:
            try:
                doc = reader.read(now)
            except (OSError, ValueError, KeyError):
                failures += 1
                if told is None or failures >= READ_TRIES:
                    raise
            else:
                failures = 0
                read_at = now
                stamp = seen
                if (says := _told(doc)) != told:
                    told = says
                    write(json.dumps(doc, ensure_ascii=False))
        sleep(WATCH_SECONDS)
