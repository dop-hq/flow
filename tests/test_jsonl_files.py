"""The line-per-record files under a runs directory stay readable when a record holds a Unicode
line separator, and when a write tore the last line."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import EventJournal, RunStartedEvent
from dopflow.moves import UnitMovedEvent, append_move, read_moves
from dopflow.resets import TaskResetEvent, append_reset, read_resets
from dopflow.stops import request_stop, stop_requested
from dopflow.tail import follow_run
from dopflow.wave_commands import WaveCommandDone, append_wave_command, read_wave_commands

SEPARATORS = ["\u2028", "\u2029", "\x85"]
TORN = [b'{"event": "half', b'{"event": "half \xe2\x80']  # the second is cut inside a character


@dataclass
class Records:
    name: str
    filename: str
    append: Callable[[Path, str], None]
    read: Callable[[Path], list[str]]  # the texts of the records, in file order


def _append_event(root: Path, text: str) -> None:
    EventJournal(root).append(RunStartedEvent(run_id="r", workflow=text, entry="build"))


def _read_events(root: Path) -> list[str]:
    return [ev.workflow for ev in EventJournal(root).read_events() if isinstance(ev, RunStartedEvent)]


def _read_tail(root: Path) -> list[str]:
    return [ev.workflow for ev in EventJournal(root).journaled() if isinstance(ev, RunStartedEvent)]


def _read_followed(root: Path) -> list[str]:
    followed = follow_run(root, decoder_for=lambda _h: None)
    texts: list[str] = []
    for item in followed:
        assert isinstance(item, RunStartedEvent)
        texts.append(item.workflow)
        if item.workflow == "after":
            break
    return texts


def _append_stop(root: Path, text: str) -> None:
    request_stop(root, {"pid": 1, "started_at": text})


FILES = [
    Records("events", "events.jsonl", _append_event, _read_events),
    Records("events-tail", "events.jsonl", _append_event, _read_tail),
    Records(
        "moves",
        "moves.jsonl",
        lambda root, text: append_move(root, UnitMovedEvent(task_id=text)),
        lambda root: [ev.task_id for ev in read_moves(root)],
    ),
    Records(
        "resets",
        "resets.jsonl",
        lambda root, text: append_reset(root, TaskResetEvent(task_id="T", reason=text)),
        lambda root: [str(getattr(ev, "reason", None)) for ev in read_resets(root)],
    ),
    Records(
        "wave-commands",
        "wave_commands.jsonl",
        lambda root, text: append_wave_command(root, WaveCommandDone(id="1", reason=text)),
        lambda root: [str(getattr(e, "reason", None)) for e in read_wave_commands(root)],
    ),
]
BY_NAME = pytest.mark.parametrize("records", FILES, ids=[f.name for f in FILES])


@BY_NAME
@pytest.mark.parametrize("separator", SEPARATORS, ids=["u2028", "u2029", "u0085"])
def test_a_record_holding_a_line_separator_reads_back_whole(
    tmp_path: Path, records: Records, separator: str
) -> None:
    text = f"one{separator}two"
    records.append(tmp_path, text)
    records.append(tmp_path, "after")
    assert records.read(tmp_path) == [text, "after"]


@BY_NAME
@pytest.mark.parametrize("torn", TORN, ids=["ascii", "mid-character"])
def test_an_append_drops_a_torn_last_line(tmp_path: Path, records: Records, torn: bytes) -> None:
    records.append(tmp_path, "before")
    path = tmp_path / records.filename
    with path.open("ab") as fh:
        fh.write(torn)
    assert records.read(tmp_path) == ["before"]
    records.append(tmp_path, "after")
    assert records.read(tmp_path) == ["before", "after"]
    assert b"half" not in path.read_bytes()


@BY_NAME
def test_an_append_keeps_a_whole_last_record_that_lacks_its_newline(tmp_path: Path, records: Records) -> None:
    records.append(tmp_path, "before")
    path = tmp_path / records.filename
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    records.append(tmp_path, "after")
    assert records.read(tmp_path) == ["before", "after"]


def test_a_torn_first_line_is_dropped(tmp_path: Path) -> None:
    (tmp_path / "events.jsonl").write_bytes(b'{"event": "' + b"x" * 200_000)
    _append_event(tmp_path, "after")
    assert _read_events(tmp_path) == ["after"]


def test_followed_journal_keeps_a_separator_inside_its_line(tmp_path: Path) -> None:
    _append_event(tmp_path, "one\u2028two")
    _append_event(tmp_path, "after")
    assert _read_followed(tmp_path) == ["one\u2028two", "after"]


@pytest.mark.parametrize("separator", SEPARATORS, ids=["u2028", "u2029", "u0085"])
def test_a_stop_request_holding_a_line_separator_is_found(tmp_path: Path, separator: str) -> None:
    _append_stop(tmp_path, f"a{separator}b")
    assert stop_requested(tmp_path, pid=1, started_at=f"a{separator}b")


def test_a_stop_request_after_a_torn_line_is_found(tmp_path: Path) -> None:
    _append_stop(tmp_path, "first")
    with (tmp_path / "stops.jsonl").open("ab") as fh:
        fh.write(TORN[1])
    _append_stop(tmp_path, "second")
    assert stop_requested(tmp_path, pid=1, started_at="second")


def _cli(*args: str) -> Any:
    return CliRunner().invoke(app, list(args), env={"COLUMNS": "200"})


def test_a_run_holding_line_separators_is_resumed_and_reported_and_blocks_no_other_run(tmp_path: Path) -> None:
    text = "".join(f"x{sep}" for sep in SEPARATORS) + "x"
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        yaml.safe_dump(
            {
                "name": "separators",
                "entry": "build",
                "modules": {"check": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "check"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.yaml"
    # JSON escapes the separators; YAML folds a raw U+0085 into a space
    tasks.write_text(
        json.dumps({"tasks": [{"id": t, "title": t, "status": "ready", "description": text} for t in ("T-1", "T-2")]}),
        encoding="utf-8",
    )
    runs = tmp_path / "runs"
    args = ["--tasks", str(tasks), "--repo", str(tmp_path), "--runs-dir", str(runs)]

    first = _cli("run", str(workflow), "--only", "T-1", *args)
    assert first.exit_code == 0, first.output
    (run_dir,) = [p for p in runs.iterdir() if p.is_dir()]
    journal = run_dir / "events.jsonl"
    lines = journal.read_bytes().split(b"\n")
    assert SEPARATORS[0].encode() in journal.read_bytes()
    # the journal of a run killed while it wrote the end of its node
    started = next(i for i, line in enumerate(lines) if b'"node_started"' in line)
    journal.write_bytes(b"\n".join(lines[: started + 1]) + b"\n" + TORN[1])

    resumed = _cli("run", str(workflow), "--only", "T-1", "--run-id", run_dir.name, *args)
    assert resumed.exit_code == 0, resumed.output
    events = EventJournal(run_dir).read_events()
    assert [ev.task.description for ev in events if isinstance(ev, RunStartedEvent) and ev.task] == [text, text]
    assert EventJournal(run_dir).reconstruct().status == "completed"

    for command in (["status"], ["report", run_dir.name]):
        res = _cli(*command, "--runs-dir", str(runs))
        assert res.exit_code == 0, res.output
    other = _cli("run", str(workflow), "--only", "T-2", *args)
    assert other.exit_code == 0, other.output
