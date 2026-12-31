"""`dop compare --html`: the arms of an experiment and the trends over waves on one offline page."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.compare import merge_journals, wave_trends
from dopflow.compare_html import _chart, _scale, _tick
from dopflow.feedback import FeedbackLine, read_feedback
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    UnitRunStartedEvent,
)
from dopflow.report import build_reports

runner = CliRunner()


def git(repo: Path, *args: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    out = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, env={**os.environ, **env})
    return out.stdout.strip()


def commit(repo: Path, message: str, files: dict[str, str]) -> str:
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def _unit(
    runs: Path,
    run_id: str,
    task: str,
    wave: str,
    *,
    arm: str,
    cost: float | None,
    files: list[str] | None = None,
    fail_first: bool = False,
) -> None:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task=task, wave_run=wave,
                             recorded_outputs=["plan.files"]))
    if files is not None:
        j.append(NodeStartedEvent(node_id="build/plan", flow="build", step_id="plan", node_type="exec", task_id=task))
        j.append(NodeCompletedEvent(node_id="build/plan", task_id=task, outputs={"plan.files": files}))
    for attempt in (1, 2) if fail_first else (1,):
        j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                                  task_id=task, attempt=attempt, harness="claude", account="seat-a",
                                  experiment="seats", arm=arm))
        j.append(SessionBoundEvent(node_id="build/implement", task_id=task, session_id=f"{run_id}-{attempt}"))
        if fail_first and attempt == 1:
            j.append(NodeFailedEvent(node_id="build/implement", task_id=task, error="gate red", cost_usd=cost))
        else:
            j.append(NodeCompletedEvent(node_id="build/implement", task_id=task, cost_usd=cost, duration_ms=60000))
    j.append(RunCompletedEvent(run_id=run_id, ok=True))


def _wave(runs: Path, wave_id: str, units: dict[str, dict[str, Any]], base: str | None = None) -> None:
    j = EventJournal(runs / wave_id)
    j.append(RunStartedEvent(run_id=wave_id, workflow="wf", entry="wave", wave_units=list(units), base_commit=base))
    for n, (task, kw) in enumerate(units.items()):
        unit_id = f"{wave_id[:-4]}0{n:03x}"
        j.append(UnitRunStartedEvent(node_id="wave/lanes", unit=task, run_id=unit_id, lane=f"lane-{task}"))
        _unit(runs, unit_id, task, wave_id, **kw)
    j.append(RunCompletedEvent(run_id=wave_id, ok=True))


def two_dirs(tmp_path: Path, base_a: str | None = None, base_b: str | None = None) -> tuple[Path, Path]:
    """Wave one in one directory, wave two (with a task without any cost) in another."""
    one, two = tmp_path / "runs-one", tmp_path / "runs-two"
    _wave(one, "20260101T000000Z-aaaa", {
        "T-1": {"arm": "solo", "cost": 1.0, "files": ["a", "b"]},
        "T-2": {"arm": "pair", "cost": 3.0, "files": ["a"]},
    }, base_a)
    _wave(two, "20260102T000000Z-bbbb", {
        "T-3": {"arm": "solo", "cost": None, "fail_first": True},
        "T-4": {"arm": "pair", "cost": 2.0, "files": ["a", "b", "c", "d"]},
    }, base_b)
    return one, two


def journals(*dirs: Path) -> list[EventJournal]:
    return merge_journals(list(dirs))


def test_a_run_found_in_two_directories_counts_once(tmp_path: Path) -> None:
    one, two = two_dirs(tmp_path)
    copy = tmp_path / "copy"
    subprocess.run(["cp", "-r", str(one), str(copy)], check=True)
    ids = [j.run_id for j in journals(one, copy, two)]
    assert len(ids) == len(set(ids)) == 6
    assert [i[:8] for i in ids] == ["20260101"] * 3 + ["20260102"] * 3  # oldest first across the directories


def test_trends_hold_one_point_per_wave_and_a_gap_stays_a_gap(tmp_path: Path) -> None:
    trends = wave_trends(journals(*two_dirs(tmp_path)), per="plan.files")
    assert [w["run_id"] for w in trends["waves"]] == ["20260101T000000Z-aaaa", "20260102T000000Z-bbbb"]
    series = {s["name"]: s for s in trends["series"]}
    assert set(series) == {"all", "seats:solo", "seats:pair"}
    solo = series["seats:solo"]["points"]
    # wave 1: T-1 costs 1.0; wave 2: T-3 has no cost at all, so it is null and not 0
    assert solo[0]["cost_per_task"] == 1.0 and solo[1]["cost_per_task"] is None
    assert solo[0]["cost_per_size"] == 0.5  # 1.0 over two files
    assert solo[1]["cost_per_size"] is None
    # failed attempts per attempt: wave 2's T-3 failed once in two attempts
    assert solo[1]["failed_attempt_share"] == 0.5 and solo[0]["failed_attempt_share"] == 0.0
    pair = series["seats:pair"]["points"]
    assert pair[0]["cost_per_task"] == 3.0 and pair[1]["cost_per_task"] == 2.0
    assert pair[1]["cost_per_size"] == 0.5
    assert series["all"]["points"][1]["tasks"] == 2


def test_estimated_cost_stays_apart_from_measured(tmp_path: Path) -> None:
    trends = wave_trends(journals(*two_dirs(tmp_path)))
    point = trends["series"][0]["points"][0]
    assert "cost_per_task_estimated" in point and point["cost_per_task_estimated"] is None
    assert point["cost_per_task"] == 2.0


def test_feedback_gives_defects_rework_and_minutes_per_judged_task(tmp_path: Path) -> None:
    fb = tmp_path / "feedback.jsonl"
    lines = [
        FeedbackLine(ts="2026-01-03", task_id="T-1", outcome="ok"),
        FeedbackLine(ts="2026-01-03", task_id="T-2", outcome="defect", defect="D1", human_minutes=30,
                     rework_cost_usd=1.5),
        FeedbackLine(ts="2026-01-03", task_id="T-4", outcome="defect", defect="D1"),
    ]
    fb.write_text("\n".join(x.model_dump_json(exclude_none=True) for x in lines) + "\n")
    feedback = read_feedback(fb)
    trends = wave_trends(journals(*two_dirs(tmp_path)), feedback=feedback)
    all_points = next(s for s in trends["series"] if s["name"] == "all")["points"]
    assert all_points[0]["defect_share"] == 0.5 and all_points[0]["rework_cost_per_judged_task"] == 0.75
    assert all_points[0]["human_minutes_per_judged_task"] == 15.0
    # wave 2: one judged task, a defect with no minutes and no rework recorded: unknown, never 0
    assert all_points[1]["defect_share"] == 1.0
    assert all_points[1]["human_minutes_per_judged_task"] is None
    assert all_points[1]["rework_cost_per_judged_task"] is None
    without = wave_trends(journals(*two_dirs(tmp_path)))
    assert next(s for s in without["series"] if s["name"] == "all")["points"][0]["defect_share"] is None


def test_marks_come_from_expectation_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c1 = commit(repo, "init", {"README": "x"})
    front = {
        "id": "exp-001", "touches": ["README"], "expects": [{"metric": "cost_total_usd", "direction": "down"}],
        "review_after": 1, "status": "open",
    }
    text = f"---\n{yaml.safe_dump(front, sort_keys=False)}---\nVerdict 20260102T000000Z-bbbb: kept.\n"
    c2 = commit(repo, "add expectation", {".dopflow/expectations/exp-001.md": text})
    c3 = commit(repo, "later", {"README": "y"})
    one, two = two_dirs(tmp_path, base_a=c1, base_b=c3)
    trends = wave_trends(journals(one, two), repo=repo)
    marks = [(m["wave"], m["kind"], m["expectation"]) for m in trends["marks"]]
    assert (1, "start", "exp-001") in marks  # the first wave whose base holds the start commit
    assert (1, "verdict", "exp-001") in marks
    assert not [m for m in trends["marks"] if m["wave"] == 0]
    assert c2 != c3


def test_marks_read_expectation_files_from_a_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    c1 = commit(repo, "init", {"README": "x"})
    lane = tmp_path / "lane"
    git(repo, "worktree", "add", "-q", str(lane), "-b", "lane")
    front = {
        "id": "exp-lane",
        "touches": ["README"],
        "expects": [{"metric": "cost_total_usd", "direction": "down"}],
        "review_after": 1,
        "status": "kept",
    }
    text = f"---\n{yaml.safe_dump(front, sort_keys=False)}---\nKept.\n"
    c2 = commit(lane, "add lane expectation", {".dopflow/expectations/exp-lane.md": text})
    one, two = two_dirs(tmp_path, base_a=c1, base_b=c2)
    trends = wave_trends(journals(one, two), repo=lane)
    marks = [(m["wave"], m["kind"], m["expectation"], m.get("commit")) for m in trends["marks"]]
    assert (1, "start", "exp-lane", c2) in marks
    assert (1, "status", "exp-lane", c2) in marks


def _page(tmp_path: Path, *extra: str) -> str:
    one, two = two_dirs(tmp_path)
    out = tmp_path / "out" / "compare.html"
    result = runner.invoke(
        app, ["compare", "--runs-dir", str(one), "--runs-dir", str(two), "--html", str(out), "--per", "plan.files",
              "--feedback", str(tmp_path / "none.jsonl"), *extra]
    )
    assert result.exit_code == 0, result.output
    return out.read_text(encoding="utf-8")


def test_the_page_is_self_contained_and_shows_every_arm_and_chart(tmp_path: Path) -> None:
    html = _page(tmp_path)
    assert html.startswith("<!DOCTYPE html>")
    assert not re.search(r"(?:src|href)\s*=\s*[\"']?(?:https?:)?//", html)
    assert "<script" not in html.lower() or 'src=' not in html.lower()
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html
    for arm in ("solo", "pair"):
        assert f"<th>{arm}</th>" in html or f">{arm}<" in html
    assert html.count("<svg") >= 6  # one chart per measure
    assert "measured" in html and "estimated" in html
    assert "aaaa" in html and "bbbb" in html  # the waves on the axis


def test_the_page_draws_an_unknown_value_as_a_gap(tmp_path: Path) -> None:
    html = _page(tmp_path)
    assert "gap" in html and "no value" in html.lower()
    assert "NaN" not in html and "None" not in html


@pytest.mark.parametrize(
    ("known", "is_share", "expected"),
    [
        ([0.03, 0.13], True, ["0%", "5%", "10%", "15%"]),
        ([0.021], True, ["0%", "1%", "2%", "3%"]),
        ([0.95], True, ["0%", "25%", "50%", "75%", "100%"]),
        ([1.0], True, ["0%", "25%", "50%", "75%", "100%"]),
        ([13.0], False, ["0", "5", "10", "15"]),
        ([295.0, 12.0], False, ["0", "100", "200", "300"]),
        ([1.4], False, ["0.0", "0.5", "1.0", "1.5"]),
        ([0.0, 0.0], False, ["0"]),
    ],
)
def test_a_chart_s_axis_ends_at_the_first_round_value_above_its_data(
    known: list[float], is_share: bool, expected: list[str]
) -> None:
    ticks = _scale(known)
    step = ticks[1] if len(ticks) > 1 else 1.0
    assert [_tick(t, step, is_share) for t in ticks] == expected
    assert ticks[-1] >= max(known)


def test_a_measure_that_is_0_in_every_wave_says_so() -> None:
    trends = {
        "waves": [{"run_id": "20260101-0000-aaaa"}],
        "marks": [],
        "series": [{"name": "all", "points": [{"rework": 0.0, "tasks": 3}]}],
    }
    svg = _chart("Rework", "rework", "$", False, trends, {"all": "#000"})
    assert "0 in every wave with a value" in svg
    assert svg.count('class="axis"') == 1


def test_compare_json_still_reads_several_runs_directories(tmp_path: Path) -> None:
    one, two = two_dirs(tmp_path)
    result = runner.invoke(app, ["compare", "--runs-dir", str(one), "--runs-dir", str(two), "--json",
                                 "--feedback", str(tmp_path / "none.jsonl")])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["tasks"] == 4


def test_every_arm_reports_findings_fixed_and_rejected(tmp_path: Path) -> None:
    from dopflow.compare import compare

    data = compare(journals(*two_dirs(tmp_path)))
    arm = data["experiments"]["seats"]["arms"]["solo"]
    assert arm["findings"] == {"fixed": 0, "rejected": 0}
    reports = build_reports(journals(*two_dirs(tmp_path)))
    assert reports["runs"]


def test_estimated_cost_is_summed_per_arm_and_averaged_per_task(tmp_path: Path) -> None:
    from dopflow.compare import compare

    runs = tmp_path / "runs"
    wave = "20260101T000000Z-aaaa"
    j = EventJournal(runs / wave)
    j.append(RunStartedEvent(run_id=wave, workflow="wf", entry="wave", wave_units=["T-1", "T-2"]))
    # T-1 runs twice, so its estimate is a sum over runs; T-2 once
    for n, (task, estimate) in enumerate([("T-1", 1.0), ("T-1", 2.0), ("T-2", 6.0)]):
        run_id = f"20260101T000000Z-000{n}"
        j.append(UnitRunStartedEvent(node_id="wave/lanes", unit=task, run_id=run_id, lane=f"lane-{task}"))
        u = EventJournal(runs / run_id)
        u.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task=task, wave_run=wave))
        u.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                                  task_id=task, harness="claude", account="seat-a", experiment="seats", arm="solo"))
        u.append(SessionBoundEvent(node_id="build/implement", task_id=task, session_id=run_id))
        u.append(NodeCompletedEvent(node_id="build/implement", task_id=task, cost_usd_estimated=estimate))
        u.append(RunCompletedEvent(run_id=run_id, ok=True))
    j.append(RunCompletedEvent(run_id=wave, ok=True))

    arm = compare(journals(runs))["experiments"]["seats"]["arms"]["solo"]
    assert arm["cost_usd"] == {"measured": None, "estimated": 9.0, "unknown": 0}
    point = wave_trends(journals(runs))["series"][0]["points"][0]
    assert point["cost_per_task_estimated"] == 4.5
    assert point["cost_per_task"] is None
