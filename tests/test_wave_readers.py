"""`dop status`, `dop report`, `dop tail` and `dop audit` on a wave run and its unit runs."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.feedback import FeedbackFile
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    PoolEndedEvent,
    PoolStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    UnitRunStartedEvent,
)
from dopflow.report import build_report, build_reports, render_report, unit_tasks
from dopflow.tail import UnitItem, follow_wave

WAVE = "20261211-0900-aaaa"
UNIT_1 = "20261211-0901-bbbb"
UNIT_2 = "20261211-0902-cccc"


def _unit(runs: Path, run_id: str, task: str, *, done: bool) -> EventJournal:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="w", entry="unit", only_task=task, wave_run=WAVE))
    j.append(NodeStartedEvent(node_id="impl", step_id="impl", flow="unit", task_id=task, node_type="exec"))
    if done:
        j.append(NodeCompletedEvent(node_id="impl", task_id=task, node_type="exec"))
        j.append(RunCompletedEvent(run_id=run_id, workflow="w", ok=True))
    return j


def _wave(tmp_path: Path, *, live: bool = True) -> Path:
    runs = tmp_path / "runs"
    wave = EventJournal(runs / WAVE)
    wave.append(RunStartedEvent(run_id=WAVE, workflow="w", entry="build", wave_units=["T-1", "T-2", "T-3"]))
    wave.append(PoolStartedEvent(node_id="lanes", units=["T-1", "T-2", "T-3"]))
    wave.append(UnitRunStartedEvent(node_id="lanes", unit="T-1", run_id=UNIT_1, lane="lane-T-1"))
    wave.append(UnitRunStartedEvent(node_id="lanes", unit="T-2", run_id=UNIT_2, lane="lane-T-2"))
    _unit(runs, UNIT_1, "T-1", done=True)
    wave.append(UnitRunEndedEvent(node_id="lanes", unit="T-1", run_id=UNIT_1, landed=True, status="ok"))
    _unit(runs, UNIT_2, "T-2", done=False)
    if live:
        (runs / "scheduler.json").write_text(
            json.dumps({"pid": os.getpid(), "wave": WAVE, "stopped_at": None, "units": {}}), encoding="utf-8"
        )
    return runs


def _invoke(*args: Any) -> str:
    res = CliRunner().invoke(app, [str(a) for a in args])
    assert res.exit_code == 0, res.output
    return res.output


def test_status_shows_the_wave_step_and_each_pools_units_with_run_status_lane_and_start_order(tmp_path: Path) -> None:
    runs = _wave(tmp_path)
    wave = json.loads(_invoke("status", "--json", "--runs-dir", runs))["wave"]
    assert wave["run_id"] == WAVE and wave["live"] and wave["step"] == "lanes"
    (pool,) = wave["pools"]
    assert [(u["id"], u["order"], u["run_id"], u["status"], u["lane"]) for u in pool["units"]] == [
        ("T-1", 1, UNIT_1, "ok", "lane-T-1"),
        ("T-2", 2, UNIT_2, "running", "lane-T-2"),
        ("T-3", 3, None, "waiting", None),
    ]
    assert pool["waiting"] == ["T-3"]
    text = " ".join(_invoke("status", "--runs-dir", runs).split())
    assert f"Wave {WAVE}" in text and "lanes ● 1/3" in text and "waiting by start order: T-3" in text
    assert UNIT_2 in text and "lane-T-2" in text


def test_status_of_a_finished_wave_shows_the_latest_wave(tmp_path: Path) -> None:
    runs = _wave(tmp_path, live=False)
    wave = json.loads(_invoke("status", "--json", "--runs-dir", runs))["wave"]
    assert wave["run_id"] == WAVE and not wave["live"]
    assert f"Wave {WAVE}" in " ".join(_invoke("status", "--runs-dir", runs).split())


def test_report_groups_a_waves_unit_runs_under_it_and_sums_them(tmp_path: Path) -> None:
    runs = _wave(tmp_path, live=False)
    data = json.loads(_invoke("report", WAVE, "--json", "--runs-dir", runs))
    assert [u["run_id"] for u in data["unit_runs"]] == [UNIT_1, UNIT_2]
    assert data["sum"]["runs"] == 3
    many = json.loads(_invoke("report", WAVE, UNIT_1, "--json", "--runs-dir", runs))
    assert [r["run_id"] for r in many["runs"]] == [WAVE]
    assert many["total"]["runs"] == 3
    text = _invoke("report", WAVE, "--runs-dir", runs)
    assert "Wave sum · 2 unit runs" in text and f"Unit run of wave {WAVE}" in text


def test_tail_follows_a_wave_and_its_unit_runs_naming_each_unit(tmp_path: Path) -> None:
    runs = _wave(tmp_path, live=False)
    EventJournal(runs / UNIT_2).append(RunCompletedEvent(run_id=UNIT_2, workflow="w", ok=True))
    EventJournal(runs / WAVE).append(RunCompletedEvent(run_id=WAVE, workflow="w", ok=True))
    items = list(follow_wave(runs / WAVE, decoder_for=lambda _h: None, sleep=lambda _s: None))
    assert {i.unit for i in items if isinstance(i, UnitItem)} == {"T-1", "T-2"}
    assert isinstance(items[-1], RunCompletedEvent)
    out = _invoke("tail", WAVE, "--runs-dir", runs)
    assert "[T-1] " in out and "[T-2] " in out


def test_audit_names_the_wave_run_of_a_unit_runs_commit(tmp_path: Path) -> None:
    runs = _wave(tmp_path, live=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
    for cmd in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", f"x\n\nDopflow: T-1 | {UNIT_1} | t"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, env={**os.environ, **env})
    data = json.loads(_invoke("audit", "HEAD", "--json", "--runs-dir", runs, "--repo", repo))
    assert data["run_id"] == UNIT_1 and data["wave_run"] == WAVE
    assert f"unit run of wave run {WAVE}" in _invoke("audit", "HEAD", "--runs-dir", runs, "--repo", repo)


def test_a_bare_tail_after_a_finished_wave_follows_the_wave_with_its_unit_runs(tmp_path: Path) -> None:
    runs = _wave(tmp_path, live=False)
    EventJournal(runs / UNIT_2).append(RunCompletedEvent(run_id=UNIT_2, workflow="w", ok=True))
    EventJournal(runs / WAVE).append(RunCompletedEvent(run_id=WAVE, workflow="w", ok=True))
    out = _invoke("tail", "--runs-dir", runs)
    assert "[T-1] " in out and "wave units=T-1,T-2,T-3" in out


def test_a_closed_wave_tail_waits_for_the_unit_runs_closes(tmp_path: Path) -> None:
    from dopflow.journal import RunClosedEvent

    runs = _wave(tmp_path, live=False)
    EventJournal(runs / WAVE).append(RunClosedEvent(run_id=WAVE, reason="x"))
    polls = []

    def sleep(_s: float) -> None:
        polls.append(1)
        EventJournal(runs / UNIT_2).append(RunClosedEvent(run_id=UNIT_2, reason="x"))

    items = list(follow_wave(runs / WAVE, decoder_for=lambda _h: None, sleep=sleep))
    assert any(isinstance(i, UnitItem) and isinstance(i.item, RunClosedEvent) for i in items)
    assert isinstance(items[-1], RunClosedEvent)


def _wave_with_steps(tmp_path: Path, *, completed: bool) -> Path:
    """A wave journal holding pool events, the wave's own flow steps and a unit task's board write."""
    runs = _wave(tmp_path, live=not completed)
    wave = EventJournal(runs / WAVE)
    wave.append(
        BoardTransitionEvent(
            task_id="T-1", task_event="start", status="in_progress", labels_added=[], labels_removed=[], ok=True
        )
    )
    wave.append(NodeStartedEvent(node_id="wave/gate", step_id="gate", flow="wave", task_id=WAVE, node_type="exec"))
    if completed:
        wave.append(NodeCompletedEvent(node_id="wave/gate", task_id=WAVE, node_type="exec", cost_usd=0.5))
        wave.append(PoolEndedEvent(node_id="lanes", landed=["T-1"], not_landed=["T-2", "T-3"]))
        wave.append(RunCompletedEvent(run_id=WAVE, workflow="w", ok=True))
    return runs


@pytest.mark.parametrize("completed", [True, False])
def test_report_counts_only_unit_tasks_of_a_wave(tmp_path: Path, completed: bool) -> None:
    runs = _wave_with_steps(tmp_path, completed=completed)
    report = build_report(EventJournal(runs / WAVE))
    assert [(t["task"], t.get("wave", False)) for t in report["tasks"]] == [("T-1", False), (WAVE, True)]
    assert [t["task"] for t in unit_tasks(report)] == []
    assert report["sum"]["tasks"] == 2
    assert build_reports([EventJournal(runs / WAVE)])["total"]["tasks"] == 2
    if completed:
        # the wave's own steps stay in the report and its cost
        assert report["cost_usd"] == 0.5
    text = render_report(report)
    assert "Task —" not in text and f"Task {WAVE}" not in text
    assert f"Wave steps {WAVE}" in text and "· 2 unit runs · 2 tasks ·" in text


def test_wave_feedback_counts_only_unit_tasks(tmp_path: Path) -> None:
    runs = _wave_with_steps(tmp_path, completed=True)
    report = build_report(EventJournal(runs / WAVE), feedback=FeedbackFile(path=tmp_path / "feedback.jsonl"))
    assert report["sum"]["feedback"]["tasks"] == 2
    assert report["feedback"]["tasks"] == 0
