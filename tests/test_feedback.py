"""`dop feedback` records human verdicts on runs in `feedback.jsonl`; reports read them.

A line is appended per verdict, a later line for the same task and defect replaces the earlier one
when read, an unknown value stays null, and the reports aggregate Escaped Defect Rate, Human Rework
Effort and True Cost per Clean Task when the file exists.
"""

import json
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.actor import Actor
from dopflow.audit import AuditTarget, build_audit, render_audit
from dopflow.cli import app
from dopflow.feedback import FeedbackLine, read_feedback, summarize
from dopflow.harnesses import register_harness, unregister_harness
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    UnitRunStartedEvent,
)
from dopflow.protocols import SessionStats

runner = CliRunner()
SAMPLE_FEEDBACK = [
    {"ts": "2026-12-17", "wave": "wave-1", "run_id": "run-1", "task_id": "TASK-101", "outcome": "defect",
     "defect": "F1", "cause": "agent", "found_by": "test", "seen_by": [], "should_have_seen": None,
     "human_minutes": None, "rework_cost_usd": None, "fix_commits": ["abc1234"], "follow_up_task": None,
     "note": "First defect note."},
    {"ts": "2026-12-17", "wave": "wave-1", "run_id": "run-2", "task_id": "TASK-102", "outcome": "defect",
     "defect": "F2", "cause": "review", "found_by": "unit/review",
     "seen_by": [{"run_id": "run-2", "node": "unit/review", "attempt": 2, "severity": "low",
                  "file": "src/example.py", "line": 36, "left_open": True}],
     "should_have_seen": None, "human_minutes": None, "rework_cost_usd": None, "fix_commits": [],
     "follow_up_task": None, "note": "Reported as low and left open."},
]


def _write_sample(path: Path) -> None:
    path.write_text("".join(json.dumps(line) + "\n" for line in SAMPLE_FEEDBACK), encoding="utf-8")
FINDING = {"id": "F2", "file": "a.py", "line": 7, "severity": "low", "body": "stale cache"}


def _run(runs: Path, run_id: str, task: str, *, cost: float = 1.0, actor: bool = False, wave: str | None = None) -> None:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task=task, wave_run=wave,
                             actor={"name": "a", "email": "a@example.com"} if actor else None))
    for attempt, findings in ((1, [FINDING, {**FINDING, "id": "F1", "severity": "high"}]), (2, [FINDING])):
        j.append(NodeStartedEvent(node_id="review", flow="build", step_id="review", node_type="agent",
                                  task_id=task, attempt=attempt))
        j.append(SessionBoundEvent(node_id="review", task_id=task, session_id=f"s{attempt}"))
        j.append(NodeCompletedEvent(node_id="review", task_id=task, cost_usd=cost / 2,
                                    outputs={"review.findings": findings}))
    j.append(RunCompletedEvent(run_id=run_id, ok=True))


def _wave(runs: Path, wave_id: str, units: dict[str, str]) -> None:
    j = EventJournal(runs / wave_id)
    j.append(RunStartedEvent(run_id=wave_id, workflow="wf", entry="wave", wave_units=list(units)))
    for task, unit_run in units.items():
        j.append(UnitRunStartedEvent(node_id="wave/lanes", unit=task, run_id=unit_run, lane=f"lane-{task}"))
        _run(runs, unit_run, task, wave=wave_id)
    j.append(RunCompletedEvent(run_id=wave_id, ok=True))


def _feedback(tmp_path: Path, *args: str, runs: Path | None = None) -> Any:
    path = tmp_path / "records" / "feedback.jsonl"
    return runner.invoke(
        app,
        ["feedback", *args, "--runs-dir", str(runs or tmp_path / "runs"), "--feedback", str(path)],
        env={"COLUMNS": "300"},
    )


def _lines(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "records" / "feedback.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


# ------------------------------------------------------------------ recording


def test_feedback_appends_a_versioned_line_and_creates_the_file_on_the_first_write(tmp_path: Path) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    assert not (tmp_path / "records").exists()
    res = _feedback(tmp_path, "r1", "--outcome", "ok", "--human-minutes", "4")
    assert res.exit_code == 0, res.output
    [line] = _lines(tmp_path)
    assert line["v"] == 1 and line["run_id"] == "r1" and line["task_id"] == "T-1" and line["outcome"] == "ok"
    assert line["human_minutes"] == 4
    # values left out stay out of the line, so they read as null, never 0
    assert "rework_cost_usd" not in line and "cause" not in line and "actor" not in line


def test_a_defect_line_carries_where_the_process_could_have_caught_it(tmp_path: Path) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    res = _feedback(tmp_path, "T-1", "--outcome", "defect", "--defect", "D1", "--cause", "review",
                    "--found-by", "machine walk", "--seen-by", "F2", "--should-have-seen", "review",
                    "--fix-commit", "abc123", "--follow-up-task", "T-9")
    assert res.exit_code == 0, res.output
    [line] = _lines(tmp_path)
    assert line["defect"] == "D1" and line["found_by"] == "machine walk" and line["should_have_seen"] == "review"
    assert line["fix_commits"] == ["abc123"] and line["follow_up_task"] == "T-9"
    # the finding is looked up in the run's journal: still in the last round, so it was left open
    assert line["seen_by"] == [{"run_id": "r1", "node": "review", "attempt": 2, "finding": "F2",
                                "severity": "low", "file": "a.py", "line": 7, "left_open": True}]


def test_a_finding_the_last_round_no_longer_holds_was_not_left_open(tmp_path: Path) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    res = _feedback(tmp_path, "r1", "--outcome", "defect", "--defect", "D1", "--seen-by", "r1:F1")
    assert res.exit_code == 0, res.output
    assert _lines(tmp_path)[0]["seen_by"][0] | {"left_open": False} == _lines(tmp_path)[0]["seen_by"][0]
    assert _lines(tmp_path)[0]["seen_by"][0]["severity"] == "high"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["r9", "--outcome", "ok"], "no run r9"),
        (["T-7", "--outcome", "ok"], "no run there ran a task T-7"),
        (["r1", "--task", "T-2", "--outcome", "ok"], "did not run task T-2"),
        (["r1", "--outcome", "defect", "--defect", "D1", "--seen-by", "F9"], "no finding F9"),
    ],
)
def test_an_unknown_run_task_or_finding_exits_1_and_writes_nothing(
    tmp_path: Path, args: list[str], message: str
) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    res = _feedback(tmp_path, *args)
    assert res.exit_code == 1
    assert message in res.output
    assert not (tmp_path / "records").exists()


def test_a_defect_needs_its_id(tmp_path: Path) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    assert _feedback(tmp_path, "r1", "--outcome", "defect").exit_code == 2


def test_a_task_id_names_its_latest_run_and_a_wave_run_its_unit_run(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1")
    _wave(runs, "20260102-0000-wave", {"T-1": "20260102-0001-bbbb", "T-2": "20260102-0002-cccc"})
    assert _feedback(tmp_path, "T-1", "--outcome", "ok").exit_code == 0
    assert _feedback(tmp_path, "20260102-0000-wave", "--task", "T-2", "--outcome", "rework").exit_code == 0
    res = _feedback(tmp_path, "20260102-0000-wave", "--outcome", "ok")
    assert res.exit_code == 1 and "--task" in res.output
    first, second = _lines(tmp_path)
    assert (first["run_id"], first["wave"]) == ("20260102-0001-bbbb", "20260102-0000-wave")
    assert (second["run_id"], second["task_id"]) == ("20260102-0002-cccc", "T-2")


def test_the_actor_is_recorded_only_when_the_run_journaled_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dopflow.cli

    monkeypatch.setattr(dopflow.cli, "git_actor", lambda repo: Actor(name="p", email="p@example.com"))
    _run(tmp_path / "runs", "r1", "T-1")
    _run(tmp_path / "runs", "r2", "T-2", actor=True)
    assert _feedback(tmp_path, "r1", "--outcome", "ok").exit_code == 0
    assert _feedback(tmp_path, "r2", "--outcome", "ok").exit_code == 0
    first, second = _lines(tmp_path)
    assert "actor" not in first
    assert second["actor"] == {"name": "p", "email": "p@example.com"}


# ------------------------------------------------------------------ reading and replacing


def test_first_version_file_reads_as_it_is(tmp_path: Path) -> None:
    path = tmp_path / "feedback.jsonl"
    _write_sample(path)
    feedback = read_feedback(path)
    assert feedback is not None and feedback.skipped == []
    assert [(line.task_id, line.defect) for line in feedback.current()] == [
        ("TASK-101", "F1"), ("TASK-102", "F2"),
    ]
    f2 = feedback.for_task("TASK-102", "run-2")[0]
    # no version field: the first version; the hand-written fields stay
    assert f2.v == 1 and f2.ts == "2026-12-17"
    assert f2.model_dump()["wave"] == "wave-1" and "left open" in f2.model_dump()["note"]
    assert f2.seen_by[0].left_open is True and f2.seen_by[0].finding is None and f2.seen_by[0].line == 36
    assert f2.human_minutes is None and f2.rework_cost_usd is None


def test_a_later_line_for_the_same_task_and_defect_replaces_the_earlier_one(tmp_path: Path) -> None:
    path = tmp_path / "feedback.jsonl"
    _write_sample(path)
    with path.open("a") as fh:
        fh.write(json.dumps({"ts": "2026-12-18", "run_id": "run-2", "task_id": "TASK-102",
                             "outcome": "defect", "defect": "F2", "should_have_seen": "unit/review"}) + "\n")
        fh.write("not json\n")
    feedback = read_feedback(path)
    assert feedback is not None and feedback.skipped == [4]
    current = feedback.for_task("TASK-102")
    assert [(v.defect, v.should_have_seen) for v in current] == [("F2", "unit/review")]


def test_a_missing_file_is_no_feedback(tmp_path: Path) -> None:
    assert read_feedback(tmp_path / "feedback.jsonl") is None


# ------------------------------------------------------------------ aggregating


def _task(task: str, total: float, estimated: float = 0.0, unknown: Sequence[str] = ()) -> dict[str, Any]:
    cost = {
        "nodes": {"implement": total} if total else {},
        "total": total,
        "estimated": {"review": estimated} if estimated else {},
        "estimated_total": estimated,
        "unknown": list(unknown),
    }
    return {"task": task, "cost_usd": cost}


def test_reports_aggregate_and_keep_unknown_apart_from_0(tmp_path: Path) -> None:
    path = tmp_path / "feedback.jsonl"
    lines = [
        FeedbackLine(ts="t", run_id="r1", task_id="T-1", outcome="ok"),
        FeedbackLine(ts="t", run_id="r2", task_id="T-2", outcome="defect", defect="D1", human_minutes=30,
                     rework_cost_usd=2.0),
        FeedbackLine(ts="t", run_id="r2", task_id="T-2", outcome="defect", defect="D2"),
        FeedbackLine(ts="t", run_id="r3", task_id="T-3", outcome="rework", rework_cost_usd_estimated=0.5),
    ]
    path.write_text("".join(line.model_dump_json() + "\n" for line in lines))
    feedback = read_feedback(path)
    assert feedback is not None
    tasks = [("r1", _task("T-1", 1.0, 0.2)), ("r2", _task("T-2", 3.0, unknown=["implement"])),
             ("r3", _task("T-3", 1.0)), ("r4", _task("T-4", 9.0)), ("r1b", _task("T-1", 0.5))]
    summary = summarize(tasks, feedback)
    assert (summary["tasks"], summary["judged"], summary["unjudged"]) == (4, 3, 1)
    assert (summary["defect_tasks"], summary["clean_tasks"]) == (1, 1)
    assert summary["escaped_defect_rate"] == round(1 / 3, 4)
    assert (summary["human_rework_minutes"], summary["human_minutes_unknown"]) == (30, 2)
    assert (summary["rework_cost_usd"], summary["rework_cost_usd_estimated"]) == (2.0, 0.5)
    assert summary["rework_cost_unknown"] == 1
    # the run cost of every judged task (T-1 in both its runs) and its rework, over 1 clean task
    assert summary["true_cost_per_clean_task"] == {
        "cost_usd": 1.0 + 0.5 + 3.0 + 1.0 + 2.0, "cost_usd_estimated": 0.2 + 0.5,
        "cost_unknown_nodes": 1, "rework_cost_unknown": 1,
    }
    # a clean task whose every cost is unknown: the true cost is unknown, not $0
    unknown = summarize([("r1", _task("T-1", 0.0, unknown=["implement"]))], feedback)["true_cost_per_clean_task"]
    assert unknown == {"cost_usd": None, "cost_usd_estimated": None, "cost_unknown_nodes": 1, "rework_cost_unknown": 0}
    nothing = summarize([("r9", _task("T-9", 1.0))], feedback)
    assert nothing["escaped_defect_rate"] is None and nothing["true_cost_per_clean_task"] is None
    assert nothing["human_rework_minutes"] is None and nothing["rework_cost_usd"] is None


def test_dop_report_and_dop_audit_show_a_tasks_current_verdict(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "r1", "T-1")
    path = tmp_path / "feedback.jsonl"
    plain = runner.invoke(app, ["report", "r1", "--runs-dir", str(runs), "--feedback", str(path), "--json"])
    assert "feedback" not in json.loads(plain.output)["tasks"][0]  # no file: no feedback at all
    _write_sample(path)
    path.write_text(path.read_text() + json.dumps(
        {"ts": "t", "run_id": "r1", "task_id": "T-1", "outcome": "defect", "defect": "D1", "cause": "agent"}) + "\n")
    res = runner.invoke(app, ["report", "r1", "--runs-dir", str(runs), "--feedback", str(path), "--json"])
    data = json.loads(res.output)
    assert [v["defect"] for v in data["tasks"][0]["feedback"]] == ["D1"]
    assert data["feedback"]["escaped_defect_rate"] == 1.0
    text = runner.invoke(app, ["report", "r1", "--runs-dir", str(runs), "--feedback", str(path)], env={"COLUMNS": "300"})
    assert "defect D1 · cause agent · human unknown · rework unknown" in text.output
    assert "Feedback · escaped defect rate 100% (1 of 1 judged tasks, 0 without verdict)" in text.output
    _run(runs, "r2", "T-2")
    total = runner.invoke(app, ["report", "r1", "r2", "--runs-dir", str(runs), "--feedback", str(path), "--json"])
    assert json.loads(total.output)["total"]["feedback"] | {"judged": 1, "unjudged": 1} == json.loads(
        total.output
    )["total"]["feedback"]
    target = AuditTarget(sha="a" * 40, run_id="r1", task_id="T-1", found_by="trailer")
    audit = build_audit(target, runs_dir=runs, repo=tmp_path, feedback=read_feedback(path))
    assert [v["defect"] for v in audit["report"]["tasks"][0]["feedback"]] == ["D1"]
    assert "defect D1 · cause agent" in render_audit(audit, runs_dir=runs)


# ------------------------------------------------------------------ --from-session


class _LogHarness:
    """A harness whose session log is one JSON line per turn: `{"turn_ms": .., "tokens": ..}`."""

    name = "logged"
    supports_subagents = False
    default_model = "m"

    def fixes_effort(self, model: str) -> bool:
        return False

    def default_effort(self, tier: str | None) -> str | None:
        return None

    def read_session_stats(self, lines: Sequence[str]) -> SessionStats | None:
        turns = [json.loads(line) for line in lines if line.startswith('{"turn_ms"')]
        if not turns:
            return None
        return SessionStats(duration_ms=sum(t["turn_ms"] for t in turns), tokens=sum(t["tokens"] for t in turns))


@pytest.fixture
def logged_harness() -> Iterator[None]:
    register_harness("logged", _LogHarness)
    try:
        yield
    finally:
        unregister_harness("logged")


def test_from_session_reads_the_log_once_through_its_harness(tmp_path: Path, logged_harness: None) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    log = tmp_path / "rework.jsonl"
    log.write_text('{"turn_ms": 1000, "tokens": 50}\n{"turn_ms": 500, "tokens": 25}\n')
    res = _feedback(tmp_path, "r1", "--outcome", "rework", "--from-session", str(log), "--harness", "logged")
    assert res.exit_code == 0, res.output
    [line] = _lines(tmp_path)
    assert line["session"] == {"path": str(log), "harness": "logged", "duration_ms": 1500, "tokens": 75}
    assert line["rework_tokens"] == 75
    # the log reports no dollar cost: the rework cost stays unknown, not $0
    assert "rework_cost_usd" not in line and "rework_cost_usd_estimated" not in line


def test_from_session_with_a_log_no_harness_reads_exits_1(tmp_path: Path, logged_harness: None) -> None:
    _run(tmp_path / "runs", "r1", "T-1")
    log = tmp_path / "other.log"
    log.write_text("plain text\n")
    res = _feedback(tmp_path, "r1", "--outcome", "rework", "--from-session", str(log), "--harness", "logged")
    assert res.exit_code == 1 and "reads" in res.output
    assert not (tmp_path / "records").exists()
