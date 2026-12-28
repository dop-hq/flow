"""Text from runners and boards cannot steer the operator's terminal through `dop`'s output."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from rich.control import Control
from rich.table import Table
from typer.testing import CliRunner

import dopflow.engine
import dopflow.scheduler
from dopflow import cli
from dopflow.engine import IntakeRefused, RunOutcome
from dopflow.journal import (
    EventJournal,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    RunState,
)
from dopflow.plain_console import PlainTextConsole
from dopflow.processes import process_identity
from dopflow.scheduler import SchedulerOutcome, UnitResult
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


def _write_minimal_workflow(tmp_path: Path, tasks: list[dict[str, Any]]) -> tuple[Path, Path]:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "brackets-wf",
                "entry": "build",
                "modules": {"check": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"id": "check", "use": "check"}]},
                "tasks": {"provider": "yaml"},
            }
        ),
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": tasks}), encoding="utf-8")
    return wf_file, tasks_file


@pytest.mark.parametrize("title", ["b [red]x", "fix [/login]"])
def test_plan_prints_bracketed_task_titles_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str
) -> None:
    wf_file, tasks_file = _write_minimal_workflow(tmp_path, [{"id": "T-1", "title": title, "status": "ready"}])
    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(cli, "console", _console(out))
    monkeypatch.setattr(cli, "err_console", _console(err))
    res = CliRunner().invoke(
        cli.app,
        [
            "plan",
            str(wf_file),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert f"T-1 — {title}" in out.getvalue()
    assert "MarkupError" not in out.getvalue() and "MarkupError" not in err.getvalue()


def test_run_prints_bracketed_intake_refusal_and_unit_error_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf_file, tasks_file = _write_minimal_workflow(
        tmp_path, [{"id": "T-1", "title": "fix [/login]", "status": "ready"}]
    )

    class RefusingEngine:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def reconcile_board(self) -> None:
            pass

        async def run(self, **kwargs: Any) -> RunOutcome:
            raise IntakeRefused("refused test_a[/login]")

    class FailingEngine(RefusingEngine):
        async def run(self, **kwargs: Any) -> RunOutcome:
            return RunOutcome(
                run_id="r-1",
                ok=False,
                events_path=tmp_path / "runs" / "r-1" / "events.jsonl",
                state=RunState(run_id="r-1", workflow="brackets-wf", entry="build"),
                error="boom test_a[/login]",
            )

    for engine_cls, expected in (
        (RefusingEngine, "run refused: refused test_a[/login]"),
        (FailingEngine, "error: boom test_a[/login]"),
    ):
        out = io.StringIO()
        err = io.StringIO()
        monkeypatch.setattr(cli, "console", _console(out))
        monkeypatch.setattr(cli, "err_console", _console(err))
        monkeypatch.setattr(dopflow.engine, "StepEngine", engine_cls)
        res = CliRunner().invoke(
            cli.app,
            [
                "run",
                str(wf_file),
                "--only",
                "T-1",
                "--tasks",
                str(tasks_file),
                "--repo",
                str(tmp_path),
                "--runs-dir",
                str(tmp_path / "runs"),
                "--no-land",
            ],
        )
        assert res.exit_code == 1, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
        assert expected in err.getvalue()
        assert "MarkupError" not in out.getvalue() and "MarkupError" not in err.getvalue()


def test_scheduler_prints_bracketed_stop_reason_and_unit_error_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf_file, tasks_file = _write_minimal_workflow(
        tmp_path, [{"id": "T-1", "title": "fix [/login]", "status": "ready"}]
    )

    class FakeScheduler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self) -> SchedulerOutcome:
            return SchedulerOutcome(
                units=[UnitResult(unit_id="T-1", ok=False, status="failed", run_id="r-1", error="boom [/login]")],
                stop_reason="parked: T-1 (reason [/login])",
            )

    out = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(cli, "console", _console(out))
    monkeypatch.setattr(cli, "err_console", _console(err))
    monkeypatch.setattr(dopflow.scheduler, "Scheduler", FakeScheduler)
    res = CliRunner().invoke(
        cli.app,
        [
            "run",
            str(wf_file),
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
            "--no-land",
        ],
    )
    assert res.exit_code == 1, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert "error: boom [/login]" in err.getvalue()
    assert "scheduler stopped: parked: T-1 (reason [/login])" in out.getvalue()
    assert "MarkupError" not in out.getvalue() and "MarkupError" not in err.getvalue()


def test_plan_planned_nodes_escapes_arms_paths_reasons_and_conditions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_file = tmp_path / "cfg-[/login]" / "settings.json"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text("{}", encoding="utf-8")
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "plan-wf",
                "entry": "build",
                "modules": {"impl": {"type": "agent", "prompt": "do it"}},
                "flows": {"build": [{"id": "impl", "use": "impl", "when": "task.tier != 't[/login]'"}]},
                "tasks": {"provider": "yaml"},
            }
        ),
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "ok", "status": "ready"}]}), encoding="utf-8")
    pol = tmp_path / "policy.yaml"
    pol.write_text(
        yaml.safe_dump(
            {
                "accounts": {
                    "acc1": {
                        "harness": "claude",
                        "settings": [str(settings_file)],
                        "models": {"task": {"default": "sonnet"}},
                    },
                    "acc2": {
                        "harness": "claude",
                        "settings": [str(settings_file)],
                        "models": {"task": {"default": "opus"}},
                    },
                },
                "experiments": {
                    "exp1": {
                        "applies_to": "task",
                        "arms": {
                            "control": {"account": "acc1", "weight": 50},
                            "candidate": {"account": "acc2", "weight": 50},
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", PlainTextConsole(file=out, width=400, color_system=None))
    monkeypatch.setattr(cli, "err_console", PlainTextConsole(file=err, width=400, color_system=None, stderr=True))
    res = CliRunner().invoke(
        cli.app,
        [
            "plan",
            str(wf),
            "--policy",
            str(pol),
            "--only",
            "T-1",
            "--tasks",
            str(tasks),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert "cfg-[/login]" in out.getvalue() and "t[/login]" in out.getvalue()
    assert ("[control]" in out.getvalue()) or ("[candidate]" in out.getvalue())


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_run_with_bracketed_label_unit_id_and_unit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    wf = repo / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "name": "wave-wf",
                "entry": "wave",
                "scheduler": {"land": "land"},
                "modules": {
                    "fail_step": {"type": "exec", "cmd": "echo 'err [/login]' >&2; exit 1"},
                    "ok": {"type": "exec", "cmd": "true"},
                },
                "flows": {
                    "wave": [
                        {
                            "id": "pool1",
                            "type": "pool",
                            "items": "wave.units",
                            "run": "unit",
                            "order": "critical-path",
                        }
                    ],
                    "unit": [{"id": "fail_step", "use": "fail_step"}],
                    "land": [{"id": "land_ok", "use": "ok"}],
                },
                "tasks": {"provider": "yaml"},
                "units": {"by": "label", "label_prefix": "epic:"},
            }
        ),
        encoding="utf-8",
    )
    tasks = repo / "tasks.yaml"
    tasks.write_text(
        yaml.safe_dump(
            {"tasks": [{"id": "T-1", "title": "fix [/login]", "status": "ready", "labels": ["epic:auth[/login]"]}]}
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "wf"], check=True)
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", PlainTextConsole(file=out, width=240, color_system=None))
    monkeypatch.setattr(cli, "err_console", PlainTextConsole(file=err, width=240, color_system=None, stderr=True))
    res = CliRunner().invoke(
        cli.app,
        [
            "run",
            str(wf),
            "--tasks",
            str(tasks),
            "--repo",
            str(repo),
            "--runs-dir",
            str(tmp_path / "runs"),
            "--no-land",
            "--harness",
            "claude",
        ],
    )
    assert isinstance(res.exception, SystemExit), f"exc={res.exception!r} stdout={out.getvalue()!r} stderr={err.getvalue()!r}"
    assert (
        "epic:auth[/login]" in out.getvalue() and "err [/login]" in err.getvalue()
    ), f"stdout={out.getvalue()!r} stderr={err.getvalue()!r}"


def test_run_detach_refusal_escapes_runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf, tasks = _write_minimal_workflow(tmp_path, [{"id": "T-1", "title": "ok", "status": "ready"}])
    runs_dir = tmp_path / "runs-[/login]"
    runs_dir.mkdir(parents=True)
    (runs_dir / "scheduler.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "process": process_identity(os.getpid()),
                "started_at": "2026-12-24T12:00:00Z",
                "lanes": 1,
                "units": {},
            }
        ),
        encoding="utf-8",
    )
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", PlainTextConsole(file=out, width=240, color_system=None))
    monkeypatch.setattr(cli, "err_console", PlainTextConsole(file=err, width=240, color_system=None, stderr=True))
    res = CliRunner().invoke(
        cli.app,
        [
            "run",
            str(wf),
            "--tasks",
            str(tasks),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(runs_dir),
            "--harness",
            "claude",
            "--detach",
        ],
    )
    assert isinstance(res.exception, SystemExit), f"exc={res.exception!r}"
    assert f"is running on {runs_dir}" in err.getvalue()


def test_plan_with_live_scheduler_escapes_runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wf, tasks = _write_minimal_workflow(tmp_path, [{"id": "T-1", "title": "ok", "status": "ready"}])
    runs_dir = tmp_path / "runs-[/login]"
    runs_dir.mkdir(parents=True)
    (runs_dir / "scheduler.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "process": process_identity(os.getpid()),
                "started_at": "2026-12-24T12:00:00Z",
                "lanes": 2,
                "units": {},
            }
        ),
        encoding="utf-8",
    )
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", PlainTextConsole(file=out, width=400, color_system=None))
    monkeypatch.setattr(cli, "err_console", PlainTextConsole(file=err, width=400, color_system=None, stderr=True))
    res = CliRunner().invoke(
        cli.app,
        [
            "plan",
            str(wf),
            "--tasks",
            str(tasks),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(runs_dir),
            "--harness",
            "claude",
        ],
    )
    assert res.exit_code == 0, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert f"running on {runs_dir}" in out.getvalue()


def test_feedback_prints_bracketed_path_and_defect_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    j = EventJournal(runs_dir / "20261224-1200-abcd")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="wf", entry="build", only_task="T-1"))
    j.append(RunCompletedEvent(run_id=j.run_id, workflow="wf", ok=True))
    fb_path = tmp_path / "dir-[/login]" / "feedback.jsonl"
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", PlainTextConsole(file=out, width=240, color_system=None))
    monkeypatch.setattr(cli, "err_console", PlainTextConsole(file=err, width=240, color_system=None, stderr=True))
    res = CliRunner().invoke(
        cli.app,
        [
            "feedback",
            j.run_id,
            "--outcome",
            "defect",
            "--defect",
            "bug [red]1",
            "--runs-dir",
            str(runs_dir),
            "--feedback",
            str(fb_path),
        ],
    )
    assert res.exit_code == 0, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert "bug [red]1" in out.getvalue() and "dir-[/login]" in out.getvalue()


def test_plan_preserves_backslash_before_bracket_in_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    title = r"escape \[0-9] and \["
    wf_file, tasks_file = _write_minimal_workflow(tmp_path, [{"id": "T-1", "title": title, "status": "ready"}])
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(cli, "console", _console(out))
    monkeypatch.setattr(cli, "err_console", _console(err))
    res = CliRunner().invoke(
        cli.app,
        [
            "plan",
            str(wf_file),
            "--only",
            "T-1",
            "--tasks",
            str(tasks_file),
            "--repo",
            str(tmp_path),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
    )
    assert res.exit_code == 0, f"stdout={out.getvalue()!r} stderr={err.getvalue()!r} exc={res.exception!r}"
    assert f"T-1 — {title}" in out.getvalue()


def test_emoji_codes_print_verbatim() -> None:
    line = "tests/test_a.py:100: AssertionError"
    out = io.StringIO()
    console = _console(out)
    console.print(line)
    console.print(line, markup=False, highlight=False)
    table = Table(title=line, caption=line)
    table.add_column(line)
    table.add_row(line)
    console.print(table)
    assert out.getvalue().count(line) == 6
