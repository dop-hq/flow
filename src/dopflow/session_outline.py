"""One run as the outline `dop session outline` prints for a yard-tui `show = "outline"` window.

A section per attempt, in journal order, with the entries Input, Session and Output. Attempts come
from the run read models, logs and prompts through the same readers as `dop session` (ADR-0001 P1,
P5). Prompts, logs and findings are outside text: they reach the document as data, without control
characters. Reads only; writes nothing.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from dopflow.journal import EventJournal, NodeStartedEvent, UnitRunStartedEvent, format_duration
from dopflow.outputs import is_findings_key
from dopflow.protocols import LogStep
from dopflow.run_read import (
    AttemptRead,
    RunRead,
    read_events,
    read_log_of_starts,
    read_prompt_file,
    read_run_starts,
    run_is_live,
)
from dopflow.session_view import LINE_CHARS, SessionNotFound, clean, prompt_changes, shortened
from dopflow.tail import may_be_file, session_log_path

Line = str | dict[str, str]

# characters that reorder how a line shows, so it reads as other than it is
_BIDI = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _printable(text: str) -> str:
    """`text` without terminal escapes, control characters and surrogates; its line breaks stay."""
    text = clean(text).expandtabs()
    return "".join(c for c in text if c == "\n" or (c not in _BIDI and unicodedata.category(c) not in ("Cc", "Cs")))


def _data(value: Any, key: str = "") -> Any:
    """`value`, the document or the part of it under `key`, with every string printable. `copy` keeps
    its line breaks, each line of an entry's `lines` stays one line, and any other string is one."""
    if isinstance(value, str):
        text = _printable(value)
        return text if key == "copy" else " ".join(text.split("\n"))
    if isinstance(value, dict):
        return {k: _data(v, k) for k, v in value.items()}
    if isinstance(value, list):
        if key != "lines":
            return [_data(v) for v in value]
        out: list[Line] = []
        for line in value:
            text = _printable(line if isinstance(line, str) else line["text"])
            for part in text.split("\n"):
                out.append(part if isinstance(line, str) else {**line, "text": part})
        return out
    return value


def _split(text: str, indent: str = "", tone: str = "") -> list[Line]:
    """The lines of `text`, each one a line of an entry."""
    lines = [indent + ln for ln in clean(text).strip("\n").splitlines()]
    return [{"text": ln, "tone": tone} for ln in lines] if tone else list(lines)


def _entry(entry_id: str, title: str, lines: list[Line], *, open: bool = False, **fields: Any) -> dict[str, Any]:
    kept = {k: v for k, v in fields.items() if v is not None and v is not False}
    return {"id": entry_id, "title": title, "open": open, "lines": lines, **kept}


# ------------------------------------------------------------------ input

# the lines the engine writes into an exec log under the command, before the command's result
_AFTER_COMMAND = re.compile(
    r"# (ran as: |exit -?\d+: retry |on the terminal: )|\[(stdout|stderr)\] |interrupted: "
)


def _command(att: AttemptRead, log: list[str], *, running: bool) -> str | None:
    """The command of an exec attempt: as journaled at its end, before that as its log opens."""
    if att.cmd is not None:
        return att.cmd
    starts = [i for i, ln in enumerate(log) if ln.startswith("$ ")]
    if not starts:
        return None
    opened = log[starts[-1] :]
    while opened and not opened[-1]:
        opened.pop()
    # a crash before the journaled end leaves the result line last; a running step has none yet
    if not running and len(opened) > 1 and re.fullmatch(r"exit -?\d+", opened[-1]):
        opened.pop()
    command = [opened[0][2:]]
    for line in opened[1:]:
        if _AFTER_COMMAND.match(line):
            break
        command.append(line)
    return "\n".join(command)


def _prompts(
    run_dir: Path, starts: list[NodeStartedEvent]
) -> list[tuple[NodeStartedEvent, str | None, OSError | None]]:
    """Each prompt the attempt's starts sent: its text, None for one whose file is gone or cannot be
    read, and the error of the latter."""
    found: list[tuple[NodeStartedEvent, str | None, OSError | None]] = []
    for start in starts:
        if not start.prompt_path:
            continue
        try:
            found.append((start, read_prompt_file(run_dir, start.prompt_path), None))
        except OSError as exc:
            found.append((start, None, exc))
    return found


def _unreadable(what: str, path: Path, exc: OSError) -> list[Line]:
    return [f"the {what} cannot be read: {type(exc).__name__}: {exc}", f"it lies at {path}"]


def _agent_input(
    run_dir: Path,
    starts: list[NodeStartedEvent],
    before: tuple[AttemptRead, list[NodeStartedEvent]] | None,
) -> list[dict[str, Any]]:
    sent = _prompts(run_dir, starts)
    lines: list[Line] = []
    for number, (start, text, error) in enumerate(sent, 1):
        if len(sent) > 1:
            kind = ", a follow-up into the continued session" if start.prompt_kind == "resume" else ""
            lines.append({"text": f"— prompt of start {number}{kind} —", "tone": "dim"})
        if error is not None:
            lines += _unreadable("prompt", run_dir / str(start.prompt_path), error)
        elif text is None:
            lines.append(f"the prompt is not kept: {run_dir / str(start.prompt_path)} does not exist")
        else:
            lines += _split(text) or ["the prompt is empty"]
    path = next((str(run_dir / str(s.prompt_path)) for s, t, _ in reversed(sent) if t is not None), None)
    if not sent:
        lines = ["no prompt was kept for this attempt: the journal names none"]
    if before is None:
        return [_entry("input", "Input", lines, file=path)]
    earlier, earlier_starts = before
    previous = _prompts(run_dir, earlier_starts)
    _, old, old_error = previous[-1] if previous else (None, None, None)
    _, new, new_error = sent[0] if sent else (None, None, None)
    if old is None:
        why = "cannot be read" if old_error else "is not kept"
        changes: list[Line] = [f"no difference to show: the prompt of #{earlier.attempt} {why}"]
    elif new is None:
        changes = [f"no difference to show: this prompt {'cannot be read' if new_error else 'is not kept'}"]
    else:
        changes = list(prompt_changes(old, new)) or [f"the prompt is the same as that of #{earlier.attempt}"]
    return [
        _entry("input", f"Input · changes since #{earlier.attempt}", changes, open=True),
        _entry("prompt", "Input · whole prompt", lines, file=path),
    ]


# ------------------------------------------------------------------ session


def _step_lines(step: LogStep) -> list[Line]:
    if step.kind == "session":
        return [{"text": f"session started · {step.title}", "tone": "dim"}]
    if step.kind == "text":
        return [*([f"{step.title}:"] if step.title else []), *_split(step.text)]
    if step.kind == "result":
        tone = "bad" if step.failed else "dim"
        head: Line = {"text": f"session {'failed' if step.failed else 'ended'} · {step.title}", "tone": tone}
        return [head, *_split(step.text)]
    text = clean(step.text).strip()
    one = "\n" not in text and len(text) <= 100
    lines: list[Line] = [f"▸ {step.title} {text}" if one and text else f"▸ {step.title}"]
    if text and not one:
        lines += _split(text, "  ")
    if step.failed:
        lines.append({"text": "  failed:", "tone": "warn"})
    if output := clean(step.output).strip("\n"):
        lines += _split(shortened(output), "    ")
    return lines


def _session_lines(run_dir: Path, starts: list[NodeStartedEvent], log_path: Path | None) -> list[Line]:
    if log_path is None:
        return ["no session log: the journal names none"]
    if not may_be_file(log_path):
        return [f"no session log: {log_path} does not exist"]
    try:
        log = read_log_of_starts(run_dir, starts)
    except Exception as exc:  # noqa: BLE001 - a log its reader fails on is named, the outline still shows
        return [f"the session log cannot be read: {type(exc).__name__}: {exc}", f"it lies at {log_path}"]
    if log is None:
        return [f"no session log: {log_path} does not exist"]
    if log.steps is not None:
        return [line for step in log.steps for line in _step_lines(step)] or ["the log holds no step yet"]
    raw = log.lines or []
    if not raw:
        return ["the log holds no line yet"]
    if log.harness is None:  # a command's output
        return _split(shortened(clean("\n".join(raw))))
    cut = [ln if len(ln) <= LINE_CHARS else f"{ln[:LINE_CHARS]} …" for ln in raw]
    note: Line = {"text": f"the harness {log.harness} has no log reader; these are the raw lines", "tone": "dim"}
    return [note, *_split("\n".join(cut))]


# ------------------------------------------------------------------ output


def _high(att: AttemptRead) -> list[dict[str, Any]]:
    return [
        f
        for key, value in att.outputs.items()
        if is_findings_key(key) and isinstance(value, list)
        for f in value
        if isinstance(f, dict) and f.get("severity") == "high"
    ]


def _location(finding: dict[str, Any]) -> str | None:
    if not finding.get("file"):
        return None
    return f"{finding['file']}:{finding['line']}" if finding.get("line") else str(finding["file"])


def _finding_lines(finding: Any) -> list[Line]:
    if not isinstance(finding, dict):
        return _split(json.dumps(finding, ensure_ascii=False), "  ")
    severity = str(finding.get("severity") or "medium")
    head = " ".join(str(p) for p in (severity, finding.get("id"), _location(finding)) if p)
    tone = "bad" if severity == "high" else ""
    return [*_split(head, "  ", tone), *_split(str(finding.get("body") or ""), "    ", tone)]


def _output_lines(att: AttemptRead, status: str, parked: str | None) -> list[Line]:
    lines: list[Line] = []
    if att.exit_code is not None:
        text = f"exit {att.exit_code}"
        lines.append({"text": text, "tone": "bad"} if att.exit_code else text)
    if att.error:
        kind = f" ({att.end_kind})" if att.end_kind and att.end_kind != "error" else ""
        lines += [{"text": f"failed{kind}:", "tone": "bad"}, *_split(shortened(clean(att.error)), "  ", "bad")]
    if parked is not None:
        lines += _split(f"parked: {shortened(clean(parked))}", tone="warn")
    elif att.waiting:
        lines += _split(f"waiting: {shortened(clean(att.waiting))}", tone="warn")
    for key, value in att.outputs.items():
        if is_findings_key(key) and isinstance(value, list):
            lines.append(f"{key}: {len(value) or 'none'}")
            lines += [line for finding in value for line in _finding_lines(finding)]
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        if "\n" in text:
            lines += [f"{key}:", *_split(text, "  ")]
        else:
            lines.append(f"{key}: {text}")
    lines += [f"{key}: left out" for key in att.absent]
    if att.edge is not None:
        lines.append(f"{att.edge.edge} → {att.edge.target} (round {att.edge.count})")
    if lines:
        return lines
    if status in ("running", "waiting"):
        return ["no output yet"]
    return ["no output: the attempt was interrupted" if status == "interrupted" else "no declared output"]


# ------------------------------------------------------------------ document


def _section(
    runs_dir: Path,
    att: AttemptRead,
    starts: list[NodeStartedEvent],
    before: tuple[AttemptRead, list[NodeStartedEvent]] | None,
    *,
    title: str,
    section_id: str,
    live: bool,
    parked: str | None,
) -> dict[str, Any]:
    run_dir = runs_dir / att.run_id
    if parked is not None:  # the run parked on this failed attempt and then went on
        att = att.model_copy(update={"status": "failed"})
    status = "interrupted" if att.status == "running" and not live else att.status
    running = status == "running"
    named = next((s.log_path for s in reversed(starts) if s.log_path), None)
    log_path = session_log_path(run_dir, named) if named else None
    file = str(log_path) if log_path is not None and may_be_file(log_path) else None

    if att.node_type == "agent":
        entries = _agent_input(run_dir, starts, before)
    elif att.node_type != "exec":
        entries = [_entry("input", "Input", [f"a {att.node_type} step runs no command"])]
    else:
        log: list[str] = []
        unread: OSError | None = None
        if file and log_path:
            try:
                log = log_path.read_text(encoding="utf-8", errors="replace").split("\n")
            except OSError as exc:
                unread = exc
        command = _command(att, log, running=running)
        if command:
            lines = _split(command)
        elif unread is not None and log_path is not None:
            lines = ["the command is not known", *_unreadable("log", log_path, unread)]
        else:
            lines = ["the command is not known: no log names it"]
        entries = [_entry("input", "Input", lines)]
    if att.node_type not in ("agent", "exec"):
        session: list[Line] = [f"a {att.node_type} step writes no log"]
    else:
        session = _session_lines(run_dir, starts, log_path)
    entries.append(_entry("session", "Session", session, open=running, file=file))

    high = _high(att)
    # the error marks a failed attempt also when the run parks on it and it reads as waiting
    red = att.status == "failed" or att.error is not None or bool(att.exit_code) or bool(high)
    copy = next((loc for f in high if (loc := _location(f))), None) or att.error
    entries.append(
        _entry(
            "output",
            "Output",
            _output_lines(att, status, parked),
            open=red,
            red=red,
            tone="bad" if red else None,
            copy=copy,
        )
    )
    note = [status, *([att.runner] if att.runner else []), *([format_duration(att.duration_ms)] if att.duration_ms else [])]
    tone = "bad" if red else {"running": "live", "waiting": "warn"}.get(status)
    section: dict[str, Any] = {"id": section_id, "title": title, "note": " · ".join(note), "open": running}
    if tone:
        section["tone"] = tone
    return {**section, "entries": entries}


def _sections(
    runs_dir: Path, run: RunRead, starts: list[list[NodeStartedEvent]], parks: dict[int, str], live: bool
) -> list[dict[str, Any]]:
    # an attempt the run parked on and whose step ran again later
    later = {(att.task_id, att.node_id): i for i, att in enumerate(run.attempts)}
    passed = {i: why for i, why in parks.items() if later[(run.attempts[i].task_id, run.attempts[i].node_id)] > i}
    tasks = {a.task_id for a in run.attempts}
    flows: dict[str, set[str]] = {}
    for att in run.attempts:
        flows.setdefault(att.step_id, set()).add(att.flow)
    last: dict[tuple[str | None, str], tuple[AttemptRead, list[NodeStartedEvent]]] = {}
    seen: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for index, (att, own) in enumerate(zip(run.attempts, starts, strict=True)):
        name = att.node_id if len(flows[att.step_id]) > 1 else att.step_id
        if len(tasks) > 1 and att.task_id:
            name = f"{att.task_id} {name}"
        section_id = f"{att.task_id}:{att.node_id}#{att.attempt}"
        seen[section_id] = seen.get(section_id, 0) + 1
        if seen[section_id] > 1:  # an attempt number that ran again
            section_id += f".{seen[section_id]}"
        key = (att.task_id, att.node_id)
        out.append(
            _section(
                runs_dir,
                att,
                own,
                last.get(key),
                title=f"{name} #{att.attempt}",
                section_id=section_id,
                live=live,
                parked=passed.get(index),
            )
        )
        last[key] = (att, own)
    return out


def _status(journaled: str, live: bool) -> str:
    """A run's status; a journal without an end reads as interrupted, also while its process runs it."""
    return "running" if live and journaled == "interrupted" else journaled


def _unit_runs(runs_dir: Path, run_id: str) -> dict[str, Any] | None:
    """The unit runs a wave run started, named with the command that outlines each."""
    units = {
        ev.run_id: ev.unit
        for ev in read_events(runs_dir, run_id)
        if isinstance(ev, UnitRunStartedEvent) and ev.run_id
    }
    if not units:
        return None
    entries = []
    for unit_run, unit in units.items():
        live = run_is_live(runs_dir, unit_run)  # asked before the journal is read, as for the run itself
        journal = EventJournal(runs_dir / unit_run)
        try:
            status = _status(journal.reconstruct().status, live) if journal.events_path.is_file() else "no journal"
        except (OSError, ValueError):
            status = "unreadable"
        command = f"dop session outline {unit_run}"
        entries.append(_entry(unit_run, f"{unit}  {unit_run}", [command], note=status, copy=command))
    return {"id": "unit-runs", "title": "unit runs", "note": str(len(entries)), "open": False, "entries": entries}


def build_outline(runs_dir: Path, run_id: str) -> dict[str, Any]:
    """The outline document of run `run_id`: `title`, `note`, `live` and `sections`.

    Raises:
        SessionNotFound: `run_id` names no run under `runs_dir`, or its journal cannot be read.
    """
    try:
        # asked before the journal is read: a run that ends in between is read once more
        live = run_is_live(runs_dir, run_id)
        run, starts, parks = read_run_starts(runs_dir, run_id)
        sections = _sections(runs_dir, run, starts, parks, live)
        units = _unit_runs(runs_dir, run_id)
    except LookupError as exc:
        raise SessionNotFound(str(exc)) from None
    except (OSError, ValueError) as exc:
        raise SessionNotFound(f"the journal of run {run_id} cannot be read: {exc}") from None
    red = sum(1 for s in sections for e in s["entries"] if e.get("red"))
    note = [_status(run.status, live), *([] if sections else ["no step started yet"]), *([f"{red} red"] if red else [])]
    document = {
        "title": " · ".join([run_id, *([", ".join(run.tasks)] if run.tasks else [])]),
        "note": " · ".join(note),
        "live": live,
        "sections": [*sections, *([units] if units else [])],
    }
    result: dict[str, Any] = _data(document)
    return result
