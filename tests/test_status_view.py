"""Compact `dop status` dashboard: progress, totals, breadcrumbs, tail, quotas, events and toggles."""

from __future__ import annotations

import io
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.journal import (
    ConfigChange,
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    PoolStartedEvent,
    ResumeConfigChangedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
    WorkflowChangedEvent,
)
from dopflow.protocols import TokenUsage
from dopflow.status_view import StatusOptions, live_footer, render_status, soft_stop_state
from dopflow.stops import request_stop


def _render(
    runs_dir: Path,
    state: dict[str, Any],
    *,
    now: float | None = None,
    options: StatusOptions | None = None,
    decoder_for: Any = None,
    width: int = 200,
) -> str:
    buf = io.StringIO()
    Console(file=buf, width=width).print(
        render_status(runs_dir, state, now=now, options=options, decoder_for=decoder_for)
    )
    return buf.getvalue()


def test_compact_dashboard_shows_progress_totals_breadcrumb_tail_and_recent_events(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    now = datetime(2026, 12, 16, 15, 30, 0, tzinfo=UTC).timestamp()

    # Finished unit run (contributes to aggregate totals and recent events)
    done_run = EventJournal(runs_dir / "20261216-1500-done")
    done_run.append(
        RunStartedEvent(
            ts="2026-12-16T15:00:00Z", run_id="20261216-1500-done", workflow="wf", entry="build", only_task="T-1"
        )
    )
    done_run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:00:05Z",
            node_id="build/impl",
            flow="build",
            step_id="impl",
            node_type="agent",
            task_id="T-1",
            harness="claude",
            model="sonnet",
            account="claude-sub",
        )
    )
    done_run.append(
        NodeCompletedEvent(
            ts="2026-12-16T15:24:00Z",
            node_id="build/impl",
            task_id="T-1",
            duration_ms=295_000,
            cost_usd=0.30,
            usage=TokenUsage(input=10_000, output=2_000, cache_read=40_000),
        )
    )
    done_run.append(RunCompletedEvent(ts="2026-12-16T15:24:01Z", run_id="20261216-1500-done", workflow="wf", ok=True))

    # Active unit run with a completed step, a failed review, and a running retry + session log
    act_dir = runs_dir / "20261216-1510-actv"
    act_run = EventJournal(act_dir)
    act_run.append(
        RunStartedEvent(
            ts="2026-12-16T15:10:00Z", run_id="20261216-1510-actv", workflow="wf", entry="build", only_task="T-2"
        )
    )
    act_run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:10:05Z",
            node_id="build/impl",
            flow="build",
            step_id="impl",
            node_type="agent",
            task_id="T-2",
            harness="claude",
            model="sonnet",
            account="claude-sub",
        )
    )
    act_run.append(
        NodeCompletedEvent(
            ts="2026-12-16T15:20:00Z",
            node_id="build/impl",
            task_id="T-2",
            duration_ms=595_000,
            cost_usd=0.20,
            usage=TokenUsage(input=8_000, output=1_500, cache_read=20_000),
        )
    )
    act_run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:20:05Z",
            node_id="build/review",
            flow="build",
            step_id="review",
            node_type="agent",
            task_id="T-2",
            attempt=1,
            harness="agy",
            model="gemini",
            account="agy-1",
        )
    )
    act_run.append(
        NodeFailedEvent(
            ts="2026-12-16T15:25:00Z",
            node_id="build/review",
            task_id="T-2",
            error="findings",
            duration_ms=295_000,
        )
    )
    log_path = act_dir / "logs" / "build_review-2.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text('{"msg": "older"}\n{"msg": "Running pytest tests/test_status_view.py"}\n', encoding="utf-8")
    os.utime(log_path, (now - 10, now - 10))
    act_run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:26:00Z",
            node_id="build/review",
            flow="build",
            step_id="review",
            node_type="agent",
            task_id="T-2",
            attempt=2,
            harness="agy",
            model="gemini",
            account="agy-1",
            log_path=str(log_path),
        )
    )

    def decode(line: str) -> str | None:
        if "Running pytest" in line:
            return "Bash: Running pytest tests/test_status_view.py"
        return None

    state = {
        "pid": os.getpid(),
        "workflow": "wf",
        "started_at": "2026-12-16T15:00:00Z",
        "lanes": 3,
        "land": "merge",
        "units": {
            "T-1": {"status": "ok", "run_id": "20261216-1500-done", "title": "Done task", "lane": "lane-T-1"},
            "T-2": {"status": "running", "run_id": "20261216-1510-actv", "title": "Active task", "lane": "lane-T-2"},
            "T-3": {
                "status": "interrupted",
                "run_id": "20261216-1512-park",
                "parked_account": "claude-sub",
                "parked_until": int(now + 900),
            },
        },
        "waiting": [{"id": "T-4", "reason": "lane full", "moved": True}],
        "accounts": [
            {
                "name": "claude-sub",
                "harness": "claude",
                "active": 1,
                "max_concurrent": 2,
                "five_hour_util": 0.80,
                "stop_five_hour": 0.90,
                "seven_day_util": 0.25,
                "stop_seven_day": 0.95,
                "blocked": False,
            }
        ],
    }

    out = _render(runs_dir, state, now=now, decoder_for=lambda _h: decode)
    # Header: progress bar, aggregate cost ($0.30 + $0.20 = $0.50), countdown
    assert "lanes 1/3" in out
    assert "1/3" in out and "cost $0.5000" in out
    assert "parked on quota: unit T-3" in out and "(in 15m00s)" in out
    # Active lane: breadcrumb, title, decoded tail line, run + step elapsed, agent activity freshness
    assert "impl✓ → review#2●" in out
    assert "└─ Active task" in out
    assert "› Bash: Running pytest tests/test_status_view.py" in out
    assert "run 20m00s · step 4m00s · active 10s ago" in out
    # Accounts with bar + Waiting moved marker + Recent events
    assert "80% / 90%" in out and "█" in out
    assert "T-4 (moved)" in out
    assert "Recent events" in out and "✓ completed" in out

    # Disabling tail & events hides those sections cleanly
    minimal = _render(
        runs_dir,
        state,
        now=now,
        options=StatusOptions(show_tail=False, show_events=False),
        decoder_for=lambda _h: decode,
    )
    assert "Bash: Running pytest" not in minimal
    assert "Recent events" not in minimal


def test_toggles_collapse_done_wave_units_and_unfinished_runs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    wave_id = "20261216-1400-wave"
    done_id = "20261216-1401-done"
    extra_id = "20261216-1300-open"

    wave = EventJournal(runs_dir / wave_id)
    wave.append(RunStartedEvent(run_id=wave_id, workflow="wf", entry="build", wave_units=["T-1", "T-2"]))
    wave.append(PoolStartedEvent(node_id="work", units=["T-1", "T-2"]))
    wave.append(UnitRunStartedEvent(node_id="work", unit="T-1", run_id=done_id, lane="lane-T-1"))
    wave.append(UnitRunEndedEvent(node_id="work", unit="T-1", run_id=done_id, landed=True, status="ok"))

    extra = EventJournal(runs_dir / extra_id)
    extra.append(RunStartedEvent(run_id=extra_id, workflow="other", entry="build", only_task="T-9"))

    state = {
        "pid": os.getpid(),
        "workflow": "wf",
        "wave": wave_id,
        "units": {"T-1": {"status": "ok", "run_id": done_id, "lane": "lane-T-1"}},
        "waiting": [{"id": "T-2", "reason": "lane full"}],
    }

    collapsed = _render(runs_dir, state, options=StatusOptions(show_done=False, show_unfinished=False))
    assert "press 'd' to show" in collapsed
    assert done_id not in collapsed
    assert "+ 1 unfinished runs outside scheduler (press 'u' to show)" in collapsed
    assert extra_id not in collapsed

    expanded = _render(runs_dir, state, options=StatusOptions(show_done=True, show_unfinished=True))
    assert done_id in expanded
    assert "Unfinished Runs" in expanded and extra_id in expanded

    footer = live_footer(StatusOptions(show_done=False, show_unfinished=False, show_tail=True, show_events=False))
    assert footer == "[d] done:off · [u] unfinished:off · [t] tail:on · [e] events:off · ↑/↓ scroll · q quit"


def test_exec_node_omits_agent_activity_and_blocked_account_shows_wait_and_clock(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    now = datetime(2026, 12, 16, 15, 30, 0, tzinfo=UTC).timestamp()

    exec_run = EventJournal(runs_dir / "20261216-1500-exec")
    exec_run.append(
        RunStartedEvent(
            ts="2026-12-16T15:00:00Z", run_id="20261216-1500-exec", workflow="wf", entry="build", only_task="T-1"
        )
    )
    exec_run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:20:00Z",
            node_id="land/lane-gate",
            flow="land",
            step_id="lane-gate",
            node_type="exec",
            task_id="T-1",
            attempt=2,
        )
    )

    state = {
        "pid": os.getpid(),
        "workflow": "wf",
        "started_at": "2026-12-16T15:00:00Z",
        "updated_at": "2026-12-16T15:25:00Z",
        "lanes": 2,
        "units": {
            "T-1": {"status": "running", "run_id": "20261216-1500-exec", "lane": "lane-T-1"},
        },
        "accounts": [
            {
                "name": "claude-sub",
                "harness": "claude",
                "active": 0,
                "max_concurrent": 2,
                "five_hour_util": 0.92,
                "stop_five_hour": 0.90,
                "seven_day_util": 0.30,
                "stop_seven_day": 0.95,
                "blocked": True,
                "reason": "five_hour >= 90%",
                "resets_at": int(now + 25 * 60),
            },
            {
                "name": "agy-1",
                "harness": "agy",
                "active": 0,
                "max_concurrent": 2,
                "five_hour_util": 0.40,
                "stop_five_hour": 0.90,
                "seven_day_util": 0.96,
                "stop_seven_day": 0.95,
                "blocked": True,
                "reason": "seven_day >= 95%",
                # Older scheduler.json shape without resets_at: 30m from updated_at -> 25m from now
                "wait_seconds": 30 * 60,
            },
        ],
    }

    out = _render(runs_dir, state, now=now)
    # Exec node shows run + step elapsed, without bogus "active/quiet/ago"
    assert "run 30m00s · step 10m00s" in out
    assert "active " not in out and "quiet " not in out and "10m00s ago" not in out
    # Blocked accounts show both countdown and local wall-clock time
    expected_clock = datetime.fromtimestamp(now + 25 * 60, tz=UTC).astimezone().strftime("%H:%M")
    assert f"blocked (five_hour >= 90%) · in 25m00s ({expected_clock})" in out
    assert f"blocked (seven_day >= 95%) · in 25m00s ({expected_clock})" in out



def test_a_soft_stop_shows_in_header_and_footer_until_it_is_undone(tmp_path: Path) -> None:
    state: dict[str, Any] = {"pid": os.getpid(), "started_at": "2026-12-16T15:00:00Z", "soft_stop": True, "units": {}}
    opts = StatusOptions()
    assert "stopping:" not in _render(tmp_path, state)
    assert live_footer(opts, stopping=soft_stop_state(tmp_path, state)).startswith("[s] stop:off · [d]")
    request_stop(tmp_path, state)
    assert "stopping: running units finish and land" in _render(tmp_path, state)
    assert live_footer(opts, stopping=soft_stop_state(tmp_path, state)).startswith("[s] stop:on · [d]")
    request_stop(tmp_path, state, undo=True)
    assert "stopping:" not in _render(tmp_path, state)


def test_a_process_without_soft_stop_gets_no_stop_key(tmp_path: Path) -> None:
    state = {"pid": os.getpid(), "started_at": "2026-12-16T15:00:00Z"}
    assert soft_stop_state(tmp_path, state) is None
    assert "[s]" not in live_footer(StatusOptions(), stopping=None)


def _resumed_run(runs_dir: Path, run_id: str) -> None:
    old, new = "a" * 64, "b" * 64
    run = EventJournal(runs_dir / run_id)
    run.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="T-1", resumed=True))
    run.append(WorkflowChangedEvent(path="workflow.yaml", parsed_sha256="c" * 64, file_sha256="d" * 64))
    run.append(
        ResumeConfigChangedEvent(
            run_id=run_id,
            changes=[
                ConfigChange(item="workflow", old=old, new=new),
                ConfigChange(item="dopflow_version", old="0.3.0", new="0.4.0"),
                ConfigChange(item="dopflow_commit", old="1" * 40, new="2" * 40),
                ConfigChange(item="node:T-1::unit/plan", old=old, new=new),
                ConfigChange(item="node:T-1::unit/review", old=old, new=None),
                ConfigChange(item="node:T-2::unit/plan", old=old, new=new),
            ],
        )
    )


SUMMARY = "resumed with changes: workflow, dopflow 1111111 → 2222222, 3 steps in 2 tasks (1 removed)"


def test_a_lane_sums_resume_changes_up_and_shows_other_warnings_in_full(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _resumed_run(runs_dir, "20261216-1500-res")
    state = {"pid": os.getpid(), "units": {"T-1": {"status": "running", "run_id": "20261216-1500-res"}}}

    out = _render(runs_dir, state)
    assert SUMMARY in out
    assert "a" * 12 not in out and "node:" not in out
    assert "warning: workflow file workflow.yaml is now dddddddddddd" in out


def test_status_without_a_scheduler_sums_resume_changes_up_and_the_report_lists_them(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _resumed_run(runs_dir, "20261216-1500-res")

    status = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)])
    assert status.exit_code == 0, status.output
    assert SUMMARY in status.output and "node:" not in status.output
    report = CliRunner().invoke(app, ["report", "20261216-1500-res", "--runs-dir", str(runs_dir)])
    assert "node:T-1::unit/review: aaaaaaaaaaaa -> removed" in report.output


def test_resume_summary_names_only_what_changed() -> None:
    def summary(*changes: ConfigChange) -> str:
        return ResumeConfigChangedEvent(run_id="r", changes=list(changes)).summary

    assert summary(ConfigChange(item="policy", old=None, new="b" * 64)) == "resumed with changes: policy"
    assert (
        summary(ConfigChange(item="dopflow_version", old="0.3.0", new="0.4.0"))
        == "resumed with changes: dopflow 0.3.0 → 0.4.0"
    )
    assert summary(ConfigChange(item="node:build/impl", old="a", new="b")) == "resumed with changes: 1 step"


def test_a_ready_account_shows_when_each_quota_window_resets(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 15, 30, 0, tzinfo=UTC).timestamp()

    def clock(at: float, fmt: str) -> str:
        return datetime.fromtimestamp(at, tz=UTC).astimezone().strftime(fmt)

    five, seven = now + 25 * 60, now + 3 * 86_400
    account = {"harness": "claude", "blocked": False}
    state = {
        "accounts": [
            {"name": "both", **account, "five_hour_resets_at": int(five), "seven_day_resets_at": int(seven)},
            {"name": "past", **account, "five_hour_resets_at": int(now - 60), "seven_day_resets_at": int(seven)},
            {"name": "unknown", **account, "five_hour_resets_at": None},
        ]
    }
    rows = _render(tmp_path / "runs", state, now=now).splitlines()
    row = {name: next(r for r in rows if f" {name} " in r) for name in ("both", "past", "unknown")}

    week = f"7d in 3d00h00m ({clock(seven, '%a %H:%M')})"
    assert f"ready · 5h in 25m00s ({clock(five, '%H:%M')}) · {week}" in row["both"]
    assert f"ready · {week}" in row["past"]
    assert row["unknown"].rstrip().endswith("ready")


def test_status_shows_effort_for_lane_recent_events_and_latest_run(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    run = EventJournal(runs_dir / "20261216-1500-eff")
    run.append(
        RunStartedEvent(
            ts="2026-12-16T15:00:00Z", run_id="20261216-1500-eff", workflow="wf", entry="build", only_task="T-1"
        )
    )
    run.append(
        NodeStartedEvent(
            ts="2026-12-16T15:00:05Z",
            node_id="build/impl",
            flow="build",
            step_id="impl",
            node_type="agent",
            task_id="T-1",
            harness="claude",
            model="opus",
            effort="high",
            account="claude-sub",
        )
    )
    state = {"pid": os.getpid(), "units": {"T-1": {"status": "running", "run_id": "20261216-1500-eff"}}}

    out = _render(runs_dir, state)
    assert "claude:opus/high (claude-sub)" in out
    assert "impl#1 started · claude:opus/high" in out

    status = CliRunner().invoke(app, ["status", "--runs-dir", str(runs_dir)])
    assert status.exit_code == 0, status.output
    assert "claude:opus/high" in status.output
    assert "(requested)" in status.output and "claude-sub" in status.output
