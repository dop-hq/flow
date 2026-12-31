"""Follow a run: its journal and the session logs of its agent nodes, in arrival order (`dop tail`).

The session log of a node is read through the decoder of the harness the node ran on (the
`harness` of its `node_started`); dopflow knows nothing of the log's format (ADR-0001 P1, P5).
A harness without a decoder shows its log lines raw.
"""

from __future__ import annotations

import errno
import json
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from dopflow.journal import (
    JournalEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunStartedEvent,
    node_key,
    parse_event,
)

LineDecoder = Callable[[str], str | None]
POLL_SECONDS = 0.5
QUIET_SECONDS = 120.0
CLOSE_POLLS = 10


@dataclass(frozen=True)
class SessionLine:
    """One step of an agent node's session: decoded by its harness, or the raw log line."""

    node_id: str
    task_id: str | None
    text: str
    raw: bool = False


class _Tail:
    """Complete lines appended to a file since the last read; a torn last line waits for its end."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0

    def read(self) -> list[str]:
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except FileNotFoundError:
            return []
        end = chunk.rfind(b"\n") + 1
        self.offset += end
        return [ln for ln in chunk[:end].decode("utf-8", errors="replace").split("\n") if ln.strip()]


@dataclass
class _Session:
    node_id: str
    task_id: str | None
    log: _Tail
    decode: LineDecoder | None

    def drain(self) -> Iterator[SessionLine]:
        for line in self.log.read():
            text: str | None
            raw = self.decode is None
            if self.decode is not None:
                try:
                    text = self.decode(line)
                except Exception:  # noqa: BLE001 - a line the decoder fails on shows raw
                    text, raw = line, True
            else:
                text = line
            if text is not None and text.strip():
                yield SessionLine(self.node_id, self.task_id, " ".join(text.split()), raw=raw)


def may_be_file(path: Path) -> bool:
    """Whether `path` is a file, or may be one that cannot be examined, such as one below a folder
    that cannot be entered, behind a dead mount or behind a link that loops; reading that one raises
    the error."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except ValueError:  # such as a null byte: no path at all
        return False
    except OSError as exc:  # only these say that nothing is there
        return exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG)


def session_log_path(run_dir: Path, log_path: str) -> Path:
    """Where a `node_started` log path lies now: under the run's own `logs/`, or at the journaled
    path when that is absolute (older journals). A relative journaled path names the file relative
    to the directory `dop run` ran in; the current directory may hold another copy of the run, so
    a relative path never resolves against it."""
    path = Path(log_path)
    own = run_dir / "logs" / path.name
    return path if not may_be_file(own) and path.is_absolute() and may_be_file(path) else own


@dataclass(frozen=True)
class Quiet:
    """Neither the journal nor a followed session log grew for `seconds`: the run may be
    interrupted (a session can also be running a long command)."""

    seconds: float


class _Follower:
    """The state of following one run: its journal tail and the session logs of its agent nodes."""

    def __init__(self, run_dir: Path, decoder_for: Callable[[str], LineDecoder | None]) -> None:
        self.run_dir = run_dir
        self.decoder_for = decoder_for
        self.journal = _Tail(run_dir / "events.jsonl")
        self.sessions: dict[str, _Session] = {}
        self.logs: dict[str, _Tail] = {}  # by journaled log path: a log read again resumes at its offset
        self.done = False

    def poll(self) -> tuple[list[JournalEvent | SessionLine], bool]:
        """What arrived since the last poll, and whether anything did."""
        out: list[JournalEvent | SessionLine] = []
        changed = False
        events = [parse_event(json.loads(line)) for line in self.journal.read()]
        # an end a later `run_started` follows was resumed past: only the latest one ends the run
        bounds = (RunStartedEvent, RunCompletedEvent, RunClosedEvent)
        latest = next((ev for ev in reversed(events) if isinstance(ev, bounds)), None)
        end = None if isinstance(latest, RunStartedEvent) else latest
        for ev in events:
            changed = True
            node_id = getattr(ev, "node_id", None)
            key = node_key(node_id, getattr(ev, "task_id", None)) if node_id is not None else None
            ending = isinstance(ev, NodeCompletedEvent | NodeFailedEvent | NodeWaitingEvent | NodeStartedEvent)
            if key is not None and ending and key in self.sessions:
                out.extend(self.sessions.pop(key).drain())
            if isinstance(ev, RunCompletedEvent | RunClosedEvent):
                for session in self.sessions.values():
                    out.extend(session.drain())
                self.sessions.clear()
                if ev is end:
                    out.append(ev)
                    self.done = True
                    return out, True
            out.append(ev)
            # only a node that ran on a harness has a session; an exec node's log is no session
            if isinstance(ev, NodeStartedEvent) and ev.harness and ev.log_path and key is not None:
                decode = self.decoder_for(ev.harness)
                log = self.logs.get(ev.log_path) or _Tail(session_log_path(self.run_dir, ev.log_path))
                self.logs[ev.log_path] = log
                self.sessions[key] = _Session(ev.node_id, ev.task_id, log, decode)
        for session in self.sessions.values():
            offset = session.log.offset
            out.extend(session.drain())
            changed = changed or session.log.offset != offset
        return out, changed


def follow_run(
    run_dir: Path,
    *,
    decoder_for: Callable[[str], LineDecoder | None],
    poll_seconds: float = POLL_SECONDS,
    quiet_seconds: float = QUIET_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[JournalEvent | SessionLine | Quiet]:
    """Journal events and session lines of the run in `run_dir`, in arrival order, until `run_completed`
    or `run_closed`; of a resumed run the last one, past those of its earlier segments.

    The session log of a node that ran on a harness (`node_started.harness` set) is followed from
    its `node_started` on; other nodes' logs (an exec node's output) are not followed; the lines it holds when the node
    completes, fails or waits come before that event. A `node_started` that names a log already
    followed (a session started again into the same log) goes on from where reading stopped.
    `decoder_for(harness)` gives the harness's line decoder, or None for raw lines. When nothing
    grows for `quiet_seconds`, one `Quiet` item marks that stretch.
    """
    follower = _Follower(run_dir, decoder_for)
    last_change = clock()
    quiet_told = False
    while True:
        items, changed = follower.poll()
        yield from items
        if follower.done:
            return
        now = clock()
        if changed:
            last_change, quiet_told = now, False
        elif not quiet_told and now - last_change >= quiet_seconds:
            quiet_told = True
            yield Quiet(now - last_change)
        sleep(poll_seconds)


@dataclass(frozen=True)
class UnitItem:
    """An event or session line of the unit run of `unit`, in a followed wave."""

    unit: str
    item: JournalEvent | SessionLine


def follow_wave(
    run_dir: Path,
    *,
    decoder_for: Callable[[str], LineDecoder | None],
    poll_seconds: float = POLL_SECONDS,
    quiet_seconds: float = QUIET_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[JournalEvent | SessionLine | UnitItem | Quiet]:
    """The wave run in `run_dir` and its unit runs, in arrival order, until the wave run's last
    `run_completed` or `run_closed`. A unit run is followed from the wave journal's
    `unit_run_started` on, from its start; each of its items comes as a `UnitItem` naming its unit.
    The unit runs' items that arrived by the wave's end come before it."""
    runs_dir = run_dir.parent
    wave = _Follower(run_dir, decoder_for)
    units: dict[str, _Follower] = {}  # by unit run id
    unit_of: dict[str, str] = {}
    last_change = clock()
    quiet_told = False
    while True:
        items, changed = wave.poll()
        # unit runs the wave started come into the poll that read their start
        for item in items:
            if isinstance(item, UnitRunStartedEvent) and item.run_id and item.run_id not in units:
                units[item.run_id] = _Follower(runs_dir / item.run_id, decoder_for)
                unit_of[item.run_id] = item.unit
        wave_ended = wave.done
        tail_events = items[-1:] if wave_ended else []
        body = items[:-1] if wave_ended else items
        yield from body
        for run_id, follower in units.items():
            if follower.done:
                continue
            unit_items, unit_changed = follower.poll()
            changed = changed or unit_changed
            for ui in unit_items:
                yield UnitItem(unit_of[run_id], ui)
        if wave_ended:
            # `dop close` closes the wave run before its unit runs: wait a little for their ends
            for _ in range(CLOSE_POLLS):
                pending = [(r, f) for r, f in units.items() if not f.done]
                if not pending:
                    break
                sleep(poll_seconds)
                for run_id, follower in pending:
                    for ui in follower.poll()[0]:
                        yield UnitItem(unit_of[run_id], ui)
            yield from tail_events
            return
        now = clock()
        if changed:
            last_change, quiet_told = now, False
        elif not quiet_told and now - last_change >= quiet_seconds:
            quiet_told = True
            yield Quiet(now - last_change)
        sleep(poll_seconds)
