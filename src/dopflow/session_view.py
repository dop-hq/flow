"""The agent sessions of past and running runs, read back for a person (`dop session`).

The rows come from the journals: every `node_started` that names a prompt file is one session start.
The prompt is dopflow's own file; the session log is read through the `LogReader` of the harness the
node ran on, so its format stays with the adapter (ADR-0001 P1, P5). Reads only; writes nothing.

Prompts and logs print as Markdown that keeps what a Markdown viewer would lose: line breaks,
`<placeholders>` and names like `__init__`.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from dopflow.choices import DEFAULT_LAST
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    attempt_ref,
    board_task,
    format_duration,
    list_run_journals,
    node_key,
    parse_event,
    read_state,
    runner_label,
    scheduler_alive,
)
from dopflow.outputs import is_findings_key
from dopflow.protocols import LogStep
from dopflow.tail import session_log_path

LogRead = Callable[[Sequence[str]], list[LogStep]]

HEAD_LINES = 6  # of a long tool output; its end tells how the command went, so more of it shows
TAIL_LINES = 12
LINE_CHARS = 500

CONTEXT_NOTES = {
    "resumed": "the session goes on from its earlier turns, which this prompt does not repeat",
    "takeover": "a new session takes over the work another session left in the lane",
    "restart": "a new session starts over on a reset lane",
}


class SessionNotFound(LookupError):
    """No run or session matches what was asked for; the message names it."""


@dataclass
class SessionStart:
    """One start of an agent node's session, as the journal tells it.

    `ref` is the attempt reference, with `.<n>` for the `n`-th start of one attempt. `context` is
    `fresh`, `resumed`, `takeover` or `restart`. `result` is `ok`, `clean` or `<n> findings` for a
    node with a findings output, `failed`, `limit`, `running`, `interrupted`, or `open` when the
    journal alone does not tell the last two apart. `prompt` is `kept`, or `gone` when the file is
    no longer in the run directory.
    """

    ref: str
    wave: str | None
    run_id: str
    task: str | None
    node: str
    attempt: int
    start: int
    runner: str
    account: str | None
    effort: str | None
    context: str
    result: str
    error: str | None
    duration: str | None
    duration_ms: int
    tokens: int
    cost_usd: float | None
    cost_usd_estimated: float | None
    started_at: str
    prompt: str
    prompt_path: str
    log_path: str | None
    previous: str | None
    harness: str
    run_dir: Path

    def row(self) -> dict[str, Any]:
        """The session as `dop session list --json` prints it."""
        data = asdict(self)
        del data["run_dir"]
        return data

    def prompt_text(self) -> str:
        """The prompt as it was sent.

        Raises:
            SessionNotFound: the file is no longer in the run directory.
        """
        try:
            return (self.run_dir / self.prompt_path).read_text(encoding="utf-8")
        except FileNotFoundError:
            raise SessionNotFound(
                f"the prompt of {self.ref} is gone: {self.run_dir / self.prompt_path} does not exist"
            ) from None


# ------------------------------------------------------------------ finding sessions


def _live_runs(runs_dir: Path) -> set[str] | None:
    """The runs the live scheduler names, or None while no scheduler runs."""
    sched = read_state(runs_dir)
    if sched is None or not scheduler_alive(sched):
        return None
    units = sched.get("units")
    live = {str(u.get("run_id")) for u in (units.values() if isinstance(units, dict) else []) if isinstance(u, dict)}
    return live | {str(sched.get("wave"))}


def _completed_result(ev: NodeCompletedEvent) -> str:
    found = [v for k, v in ev.outputs.items() if is_findings_key(k) and isinstance(v, list)]
    if not found:
        return "ok"
    count = sum(len(v) for v in found)
    return f"{count} finding{'' if count == 1 else 's'}" if count else "clean"


def run_sessions(journal: EventJournal, *, live: set[str] | None = None) -> list[SessionStart]:
    """The session starts of one run in journal order. `live` holds the runs a live scheduler names."""
    events = journal.read_events()
    run_id, run_dir = journal.run_id, journal.run_dir
    wave: str | None = None
    found: list[SessionStart] = []
    node_ids: list[str] = []
    open_starts: dict[str, SessionStart] = {}
    bound: dict[str, set[str]] = {}
    last_of: dict[str, SessionStart] = {}
    ended = False

    def interrupt(starts: list[SessionStart]) -> None:
        for s in starts:
            s.result = "interrupted"

    for ev in events:
        if isinstance(ev, RunStartedEvent):
            wave = ev.wave_run or (run_id if ev.wave_units is not None else wave)
            interrupt(list(open_starts.values()))
            open_starts.clear()
            ended = False
        elif isinstance(ev, RunCompletedEvent | RunClosedEvent):
            ended = True
        elif isinstance(ev, NodeStartedEvent) and ev.prompt_path and ev.harness:
            key = node_key(ev.node_id, ev.task_id)
            if key in open_starts:
                interrupt([open_starts.pop(key)])
            before = last_of.get(key)
            start = SessionStart(
                ref="",
                wave=wave,
                run_id=run_id,
                # a wave's own steps run under the wave run's id, which is no task
                task=board_task(ev.task_id, run_id),
                node=ev.node_id,
                attempt=ev.attempt,
                start=before.start + 1 if before is not None and before.attempt == ev.attempt else 1,
                runner=runner_label(ev.harness, ev.model) or ev.harness,
                account=ev.account,
                effort=ev.effort,
                context=ev.switch_mode if ev.switch_mode in ("takeover", "restart") else "fresh",
                result="open",
                error=None,
                duration=None,
                duration_ms=0,
                tokens=0,
                cost_usd=None,
                cost_usd_estimated=None,
                started_at=ev.ts,
                prompt="kept" if (run_dir / ev.prompt_path).is_file() else "gone",
                prompt_path=ev.prompt_path,
                log_path=str(session_log_path(run_dir, ev.log_path)) if ev.log_path else None,
                previous=None,
                harness=ev.harness,
                run_dir=run_dir,
            )
            found.append(start)
            node_ids.append(ev.step_id)
            open_starts[key] = last_of[key] = start
        elif isinstance(ev, SessionBoundEvent):
            key = node_key(ev.node_id, ev.task_id)
            known = bound.setdefault(key, set())
            # the runner names the session it runs: one it named before goes on from its earlier turns
            if key in open_starts and ev.session_id in known:
                open_starts[key].context = "resumed"
            known.add(ev.session_id)
        elif isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent):
            ending = open_starts.pop(node_key(ev.node_id, ev.task_id), None)
            if ending is None:
                continue
            ending.duration_ms = ev.duration_ms
            ending.duration = format_duration(ev.duration_ms)
            ending.tokens = ev.tokens
            ending.cost_usd, ending.cost_usd_estimated = ev.cost_usd, ev.cost_usd_estimated
            if isinstance(ev, NodeCompletedEvent):
                ending.result = _completed_result(ev)
            elif isinstance(ev, NodeFailedEvent):
                ending.result, ending.error = "failed", ev.error
            else:
                ending.result, ending.error = "limit", ev.reason
    for s in open_starts.values():
        if ended or (live is not None and run_id not in live):
            s.result = "interrupted"
        elif live is not None:
            s.result = "running"

    # the reference names the step, and its flow too where two flows of the run share the step's name
    flows_of: dict[tuple[str | None, str], set[str]] = {}
    for s, step in zip(found, node_ids, strict=True):
        flows_of.setdefault((s.task, step), set()).add(s.node)
    previous: dict[tuple[str | None, str], str] = {}
    for s, step in zip(found, node_ids, strict=True):
        name = step if len(flows_of[s.task, step]) == 1 else s.node
        s.ref = attempt_ref(run_id, s.task, name, s.attempt) + (f".{s.start}" if s.start > 1 else "")
        s.previous = previous.get((s.task, s.node))
        previous[s.task, s.node] = s.ref
    return found


def _wave_of(journal: EventJournal) -> str | None:
    """The wave run that started this unit run, read from the journal's first `run_started` alone."""
    try:
        with journal.events_path.open(encoding="utf-8") as fh:
            for line in fh:
                if '"run_started"' in line and isinstance(ev := parse_event(json.loads(line)), RunStartedEvent):
                    return ev.wave_run
    except (OSError, ValueError):
        pass
    return None


def list_sessions(runs_dir: Path, run_id: str | None = None, *, last: int = DEFAULT_LAST) -> list[SessionStart]:
    """The sessions of `run_id` (a wave run with its unit runs), or of the `last` waves and runs of
    their own that hold any: the newest wave or run first, within it each run's sessions in order.

    Raises:
        SessionNotFound: `run_id` names no run under `runs_dir`.
    """
    groups: dict[str, list[EventJournal]] = {}
    for journal in list_run_journals(runs_dir):
        groups.setdefault(_wave_of(journal) or journal.run_id, []).append(journal)
    live = _live_runs(runs_dir)
    if run_id is not None:
        if run_id in groups:
            journals = groups[run_id]
        elif (runs_dir / run_id / "events.jsonl").is_file():
            journals = [EventJournal(runs_dir / run_id)]
        else:
            raise SessionNotFound(f"no run {run_id} in {runs_dir}")
        return [s for j in journals for s in run_sessions(j, live=live)]
    out: list[SessionStart] = []
    taken = 0
    for journals in reversed(list(groups.values())):
        if taken >= last:
            break
        sessions = [s for j in journals for s in run_sessions(j, live=live)]
        taken += bool(sessions)
        out += sessions
    return out


def find_session(runs_dir: Path, ref: str) -> SessionStart:
    """The session start `ref` names (`dop session list` prints the references).

    Raises:
        SessionNotFound: no such run, or no such session in it.
    """
    run_id = ref.split("/", 1)[0]
    if run_id in ("", ".", "..") or not (runs_dir / run_id / "events.jsonl").is_file():
        raise SessionNotFound(f"no run {run_id or ref!r} in {runs_dir}")
    sessions = run_sessions(EventJournal(runs_dir / run_id), live=_live_runs(runs_dir))
    for s in sessions:
        if s.ref == ref:
            return s
    raise SessionNotFound(f"no session {ref}; dop session list {run_id} prints the run's sessions")


# ------------------------------------------------------------------ readable text

_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_LOST = re.compile(r"<|(?<![^\W_])_+|_+(?![^\W_])")  # a tag, or underscores at a word's edge


def clean(text: str) -> str:
    """`text` without terminal escapes and control characters; a line redrawn in place (a progress
    bar's carriage returns) keeps its last state."""
    text = text.replace("\r\n", "\n")
    lines = (ln.rstrip("\r").rsplit("\r", 1)[-1] for ln in text.split("\n"))
    return _ESCAPES.sub("", "\n".join(lines))


def fenced(text: str, language: str = "") -> str:
    """`text` as a Markdown code block whose fence is longer than any run of backticks in it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def _json_block(line: str) -> str | None:
    """A line that is a JSON list or object, indented over several lines; None for any other line."""
    text = line.strip()
    if text[:1] + text[-1:] not in ("[]", "{}") or len(text) < 3:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return json.dumps(value, ensure_ascii=False, indent=2) if value else None


def _keep_literals(line: str) -> str:
    """Escapes, outside code spans, what a Markdown viewer would swallow: `<tags>` and outer underscores."""
    def escaped(text: str) -> str:
        return _LOST.sub(lambda m: "".join(f"\\{char}" for char in m[0]), text)

    out, at = [], 0
    for span in _CODE_SPAN.finditer(line):
        out += [escaped(line[at : span.start()]), span.group(0)]
        at = span.end()
    return "".join([*out, escaped(line[at:])])


def readable(text: str) -> str:
    """`text` as Markdown that shows as it was written: each line break stays, a line of JSON is
    indented over several lines in a code block, and an open code block is closed."""
    out: list[str] = []
    fence = ""
    for line in clean(text).split("\n"):
        mark = _FENCE.match(line)
        if fence:
            out.append(line)
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = ""
        elif mark:
            fence = mark[1]
            out.append(line)
        elif block := _json_block(line):
            out += ["", fenced(block, "json"), ""]
        elif line.strip():
            out.append(_keep_literals(line.rstrip()) + "  ")
        else:
            out.append("")
    if fence:
        out.append(fence)
    return "\n".join(out).strip("\n")


def _lines(text: str) -> list[str]:
    """The lines a diff compares: those of `text`, a line of JSON indented over several."""
    return [part for line in clean(text).splitlines() for part in (_json_block(line) or line).split("\n")]


# ------------------------------------------------------------------ rendering


def _header(s: SessionStart) -> str:
    parts = [s.runner, *([f"effort {s.effort}"] if s.effort else []), *([f"via {s.account}"] if s.account else [])]
    result = f"{s.result} after {s.duration}" if s.duration else s.result
    lines = [f"`{s.ref}`", "", f"**Runner** {_keep_literals(' · '.join(parts))}  "]
    note = CONTEXT_NOTES.get(s.context)
    lines.append(f"**Context** {s.context}{f': {note}' if note else ''}  ")
    lines.append(f"**Result** {result}")
    if s.error:
        lines += ["", fenced(clean(s.error))]
    return "\n".join(lines)


def render_prompt(s: SessionStart) -> str:
    """The prompt of a session start as Markdown, under a header that says how the session ran."""
    return f"{_header(s)}\n\n---\n\n{readable(s.prompt_text())}\n"


def prompt_changes(before: str, after: str) -> list[str]:
    """The lines of the unified diff from the prompt `before` to `after`, without its file header;
    empty when nothing changed."""
    return list(difflib.unified_diff(_lines(before), _lines(after), n=2, lineterm=""))[2:]


def render_diff(s: SessionStart, before: SessionStart | None) -> str:
    """What changed between the prompt of `before`, the node's previous session start in the run, and
    the prompt of `s`, as Markdown."""
    head = _header(s)
    if before is None:
        return f"{head}\n\n---\n\nThis is the node's first session in the run: no earlier prompt to compare.\n"
    diff = prompt_changes(before.prompt_text(), s.prompt_text())
    if not diff:
        return f"{head}\n\n---\n\nThe prompt is the same as that of `{before.ref}`.\n"
    blocks: list[list[str]] = []
    for line in diff:
        if line.startswith("@@"):
            blocks.append([])
        else:
            blocks[-1].append(line)
    body = "\n\n".join(fenced("\n".join(b), "diff") for b in blocks)
    return f"{head}\n\n---\n\nChanges since `{before.ref}`:\n\n{body}\n"


def shortened(text: str) -> str:
    """A tool's output cut to its first and last lines, each cut to `LINE_CHARS`, with a note in
    place of what is left out."""
    lines = [ln if len(ln) <= LINE_CHARS else f"{ln[:LINE_CHARS]} …" for ln in text.split("\n")]
    left_out = len(lines) - HEAD_LINES - TAIL_LINES
    if left_out <= 1:
        return "\n".join(lines)
    return "\n".join([*lines[:HEAD_LINES], "", f"… {left_out} lines left out …", "", *lines[-TAIL_LINES:]])


def _render_step(step: LogStep, full: bool) -> str:
    title = _keep_literals(step.title)
    if step.kind == "session":
        return f"---\n\n**Session started** · {title}"
    if step.kind == "text":
        by = f"*{title}:*\n\n" if title else ""
        return by + readable(step.text.strip())
    if step.kind == "result":
        head = f"---\n\n**Session {'failed' if step.failed else 'ended'}** · {title}"
        return f"{head}\n\n{readable(step.text)}" if step.text else head
    text = clean(step.text).strip()
    head = f"**▸ {title}**"
    if text and "\n" not in text and "`" not in text and len(text) <= 100:
        head += f" `{text}`"
    elif text:
        head += f"\n\n{fenced(text)}"
    output = clean(step.output).strip("\n")
    if step.failed:
        head += "\n\n*failed:*"
    if output:
        head += f"\n\n{fenced(output if full else shortened(output))}"
    return head


def render_log(s: SessionStart, read: LogRead | None, *, full: bool = False) -> str:
    """The session log of `s` as Markdown: one block per step, as the harness's `LogReader` reads
    it, or the raw lines without one. Starts of an attempt that share a log show together.

    Raises:
        SessionNotFound: the log is not in the run directory.
    """
    path = Path(s.log_path) if s.log_path else None
    if path is None or not path.is_file():
        raise SessionNotFound(f"no session log of {s.ref}{f': {path} does not exist' if path else ''}")
    lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").split("\n") if ln.strip()]
    steps = read(lines) if read is not None else None
    if steps is None:
        body = f"The harness `{s.harness}` has no log reader; these are the raw lines.\n\n" + fenced(clean("\n".join(lines)))
    else:
        body = "\n\n".join(_render_step(step, full) for step in steps) or "The log holds no step yet."
    return f"{_header(s)}\n\n{body}\n"
