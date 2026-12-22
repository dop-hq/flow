"""Tests for human-readable duration formatting across reports, board notes, tail/events, and status."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    format_duration,
    format_event,
)
from dopflow.report import (
    build_report,
    build_reports,
    render_report,
    render_reports,
    run_summary_note,
)


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [
        (-100, "0.0s"),
        (0, "0.0s"),
        (100, "0.1s"),
        (42_300, "42.3s"),
        (59_949, "59.9s"),
        (59_950, "1m 0s"),
        (60_000, "1m 0s"),
        (304_000, "5m 4s"),
        (3_599_000, "59m 59s"),
        (3_600_000, "1h 0m 0s"),
        (18_347_100, "5h 5m 47s"),
        (86_400_000, "1d 0h 0m 0s"),
        (93_784_000, "1d 2h 3m 4s"),
        (2 * 86_400_000 + 3 * 3_600_000 + 4 * 60_000 + 5_000, "2d 3h 4m 5s"),
    ],
)
def test_format_duration_boundaries(duration_ms: int, expected: str) -> None:
    assert format_duration(duration_ms) == expected


def test_format_event_uses_human_readable_durations() -> None:
    completed = NodeCompletedEvent(node_id="flow/impl", task_id="T1", duration_ms=18_347_100, tokens=100)
    failed = NodeFailedEvent(
        node_id="flow/test", task_id="T1", end_kind="error", error="boom", duration_ms=304_000, tokens=50
    )
    run_done = RunCompletedEvent(run_id="r1", ok=True, duration_ms=93_784_000)

    assert "5h 5m 47s" in format_event(completed)
    assert "18347.1s" not in format_event(completed)
    assert "5m 4s" in format_event(failed)
    assert "304.0s" not in format_event(failed)
    assert "1d 2h 3m 4s" in format_event(run_done)
    assert "93784.0s" not in format_event(run_done)


def test_report_board_note_and_json_durations(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    wave_j = EventJournal(runs_dir / "wave-1")
    wave_j.append(RunStartedEvent(run_id="wave-1", workflow="wf", entry="wave", wave_units=["T1"]))
    wave_j.append(RunCompletedEvent(run_id="wave-1", ok=True, duration_ms=18_347_100))

    unit_j = EventJournal(runs_dir / "unit-1")
    unit_j.append(RunStartedEvent(run_id="unit-1", workflow="wf", entry="task", only_task="T1", wave_run="wave-1"))
    unit_j.append(
        NodeStartedEvent(node_id="task/impl", flow="task", step_id="impl", node_type="agent", task_id="T1", attempt=1)
    )
    unit_j.append(NodeCompletedEvent(node_id="task/impl", task_id="T1", duration_ms=304_000, tokens=100))
    unit_j.append(
        NodeStartedEvent(node_id="task/test", flow="task", step_id="test", node_type="exec", task_id="T1", attempt=1)
    )
    unit_j.append(NodeCompletedEvent(node_id="task/test", task_id="T1", duration_ms=3_600_000))
    unit_j.append(RunCompletedEvent(run_id="unit-1", ok=True, duration_ms=3_904_000))

    # Machine-readable journal keeps integer duration_ms
    raw_lines = [json.loads(line) for line in unit_j.events_path.read_text(encoding="utf-8").splitlines()]
    node_done_raw = [r for r in raw_lines if r["event"] == "node_completed"]
    assert node_done_raw[0]["duration_ms"] == 304_000
    assert isinstance(node_done_raw[0]["duration_ms"], int)

    unit_report = build_report(unit_j)
    # Machine-readable report dict (used by dop report --json) keeps integer duration_ms
    assert unit_report["duration_ms"] == 3_904_000
    assert isinstance(unit_report["duration_ms"], int)
    assert unit_report["tasks"][0]["duration_ms"]["total"] == 3_904_000
    assert unit_report["tasks"][0]["duration_ms"]["attempts"][0]["duration_ms"] == 304_000

    # Rendered unit report: header, task total, attempt lines
    unit_text = render_report(unit_report)
    assert "Run unit-1 · workflow=wf · completed · 1h 5m 4s" in unit_text
    assert "  time 1h 5m 4s" in unit_text
    assert "    task/impl attempt 1 (run unit-1): 5m 4s completed" in unit_text
    assert "    task/test attempt 1 (run unit-1): 1h 0m 0s completed" in unit_text

    # Board run summary note
    note = run_summary_note(unit_report, "T1")
    assert "dopflow run unit-1 completed · 1h 5m 4s" in note

    # Wave report: wave header + wave sum
    wave_report = build_report(wave_j)
    wave_text = render_report(wave_report)
    assert "Run wave-1 · workflow=wf · completed · 5h 5m 47s" in wave_text
    assert "Wave sum · 0 unit runs · 0 tasks · 5h 5m 47s" in wave_text

    # Multi-run total row
    multi = build_reports([wave_j, unit_j])
    assert multi["total"]["duration_ms"] == 22_251_100
    multi_text = render_reports(multi)
    assert "Total · 2 runs · 1 tasks · 0 failed · 0 parked · 6h 10m 51s" in multi_text


def test_status_cli_renders_human_readable_duration(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    j = EventJournal(runs_dir / "r-status")
    j.append(RunStartedEvent(run_id="r-status", workflow="wf", entry="task", only_task="T1"))
    j.append(RunCompletedEvent(run_id="r-status", ok=True, duration_ms=18_347_100))

    runner = CliRunner()
    res = runner.invoke(app, ["status", "--runs-dir", str(runs_dir)])
    assert res.exit_code == 0, res.output
    assert "duration=5h 5m 47s" in res.output
    assert "18347100ms" not in res.output
