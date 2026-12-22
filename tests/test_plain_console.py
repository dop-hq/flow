"""Text from runners and boards cannot steer the operator's terminal through `dop`'s output."""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

import pytest
from rich.control import Control
from rich.table import Table
from typer.testing import CliRunner

from dopflow import cli
from dopflow.journal import EventJournal, NodeStartedEvent, RunCompletedEvent, RunStartedEvent
from dopflow.plain_console import PlainTextConsole
from dopflow.status_view import render_status

EVIL = "a\x1b]0;owned\x1b\\b\x1b[2Jc\x9b2Jde\x1b[31mf\x08"


def _console(out: io.StringIO, **kw: Any) -> PlainTextConsole:
    return PlainTextConsole(file=out, width=200, color_system=None, **kw)


def test_control_characters_go_and_text_lines_and_cursor_control_stay() -> None:
    out = io.StringIO()
    console = _console(out, force_terminal=True)
    console.print(f"{EVIL}\r\nnext", markup=False, highlight=False)
    table = Table("T")
    table.add_row(EVIL)
    console.print(table)
    assert out.getvalue().startswith("abcdef\nnext\n")
    assert "\x1b" not in out.getvalue() and out.getvalue().count("abcdef") == 2
    console.control(Control.home())
    assert out.getvalue().endswith("\x1b[H")


def test_a_sequence_rich_took_apart_stays_as_inert_text() -> None:
    out = io.StringIO()
    console = _console(out, force_terminal=True)
    console.print("a\x1b]0;owned\x07b", markup=False, highlight=False)  # Rich drops the bell itself
    console.print("a\x1b[2Jb", markup=False)  # the highlighter styles the bracket on its own
    assert out.getvalue() == "a]0;ownedb\na[2Jb\n"


def test_a_link_in_markup_prints_its_text_only() -> None:
    out = io.StringIO()
    PlainTextConsole(file=out, force_terminal=True, color_system="truecolor", width=80).print(
        "[link=https://x.test/\x1b]0;owned]click[/link]", highlight=False
    )
    assert "\x1b]8" not in out.getvalue() and "click" in out.getvalue()


def test_status_tables_print_markup_from_boards_as_text(tmp_path: Path) -> None:
    markup = "[link=https://x.test]r[/link] [/x]"
    state = {
        "pid": os.getpid(),
        "started_at": "2026-12-16T15:00:00Z",
        "units": {},
        "waiting": [{"id": markup, "reason": markup}],
        "accounts": [{"name": markup, "harness": "claude"}],
    }
    run = EventJournal(tmp_path / "20261216-1500-mark")
    run.append(RunStartedEvent(run_id=run.run_id, workflow=markup, entry="build", only_task=markup))
    out = io.StringIO()
    PlainTextConsole(file=out, width=300).print(render_status(tmp_path, state))
    assert out.getvalue().count(markup) == 5


def test_styles_stay() -> None:
    out = io.StringIO()
    PlainTextConsole(file=out, force_terminal=True, color_system="standard").print("[red]x[/red]")
    assert out.getvalue() == "\x1b[31mx\x1b[0m\n"


def test_dop_prints_through_the_plain_text_console() -> None:
    assert isinstance(cli.console, PlainTextConsole) and isinstance(cli.err_console, PlainTextConsole)


def _run(runs_dir: Path, *, ended: bool) -> EventJournal:
    run = EventJournal(runs_dir / "20261216-1500-evil")
    run.append(RunStartedEvent(run_id=run.run_id, workflow="wf", entry="build", only_task="T-1"))
    run.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            node_type="agent",
            task_id="T-1",
            harness="unknown",
            log_path="logs/impl.jsonl",
        )
    )
    log = run.run_dir / "logs" / "impl.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(f"tail {EVIL}\n", encoding="utf-8")
    if ended:
        run.append(RunCompletedEvent(run_id=run.run_id, workflow="wf", ok=False, error=f"[/x] {EVIL}"))
    return run


@pytest.mark.parametrize("command", ["tail", "status"])
def test_session_lines_and_errors_print_as_plain_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    run = _run(tmp_path, ended=True)
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", _console(out, force_terminal=True))
    args = [run.run_id] if command == "tail" else []
    res = CliRunner().invoke(cli.app, [command, *args, "--runs-dir", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert ("tail abcdef" if command == "tail" else "Error: [/x] abcdef") in out.getvalue()
    assert "\x1b" not in out.getvalue() and "\x08" not in out.getvalue()


def test_the_live_status_view_prints_session_lines_titles_and_reasons_as_plain_text(tmp_path: Path) -> None:
    run = _run(tmp_path, ended=False)
    state = {
        "pid": os.getpid(),
        "started_at": "2026-12-16T15:00:00Z",
        "units": {"T-1": {"status": "running", "run_id": run.run_id, "title": f"title {EVIL}"}},
        "waiting": [{"id": "T-2", "reason": f"reason {EVIL}"}],
    }
    out = io.StringIO()
    _console(out, force_terminal=True).print(
        render_status(tmp_path, state, decoder_for=lambda _h: lambda _raw: f"tail {EVIL}")
    )
    text = out.getvalue()
    assert "tail abcdef" in text and "title abcdef" in text and "reason abcdef" in text
    assert "\x1b" not in text
