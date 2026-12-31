"""The PDCA loop's Check step: `dop compare` aggregates experiment arms and hotspots over run
journals and human verdicts, and the evaluate-wave collector reads both."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.compare import CompareError, compare, render_compare
from dopflow.feedback import FeedbackLine, read_feedback
from dopflow.journal import (
    BoardTransitionEvent,
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    PassEndedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    UnitRunStartedEvent,
    WorkDiscardedEvent,
)
from dopflow.protocols import TaskPark
from dopflow.schema import PolicySpec

runner = CliRunner()
REPO = Path(__file__).resolve().parents[1]
POLICY = {
    "accounts": {"seat-a": {"harness": "claude"}, "seat-b": {"harness": "claude"}},
    "experiments": {
        "seats": {
            "applies_to": "task",
            "min_samples_per_arm": 2,
            "arms": {"solo": {"account": "seat-a"}, "pair": {"account": "seat-b"}},
        }
    },
}


def _run(
    runs: Path,
    run_id: str,
    task: str,
    *,
    arm: str | None = None,
    plan: str | None = None,
    files: list[str] | None = None,
    cost: float | None = 1.0,
    attempts: int = 1,
    ok: bool = True,
    wave: str | None = None,
    wait: bool = False,
    head: str | None = None,
    base_head: str | None = None,
    review_rounds: int = 0,
    pass_landed: bool | None = None,
    discarded: bool = False,
    park: bool = False,
) -> None:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task=task, wave_run=wave,
                            recorded_outputs=["plan.files"]))
    if plan is not None:
        j.append(NodeStartedEvent(node_id="build/plan", flow="build", step_id="plan", node_type="exec", task_id=task))
        outputs: dict[str, Any] = {"experiment.plan": plan}
        if files is not None:
            outputs["plan.files"] = files
        j.append(NodeCompletedEvent(node_id="build/plan", task_id=task, outputs=outputs))
    for attempt in range(1, attempts + 1):
        j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                                  task_id=task, attempt=attempt, harness="claude", account="seat-a",
                                  experiment="seats" if arm else None, arm=arm))
        j.append(SessionBoundEvent(node_id="build/implement", task_id=task, session_id=f"{run_id}-{attempt}"))
        if wait:
            j.append(NodeWaitingEvent(node_id="build/implement", task_id=task, reason="quota", until="later"))
        if attempt == attempts and (ok or head is not None):
            j.append(NodeCompletedEvent(node_id="build/implement", task_id=task, cost_usd=cost, head=head))
        else:
            j.append(NodeFailedEvent(node_id="build/implement", task_id=task, error="gate red", cost_usd=cost))
    for rnd in range(1, review_rounds + 1):
        j.append(NodeStartedEvent(node_id="build/review", flow="build", step_id="review", node_type="agent",
                                  task_id=task, attempt=rnd, harness="claude", account="seat-a"))
        j.append(NodeCompletedEvent(node_id="build/review", task_id=task, outputs={"review.findings": []}))
    if discarded:
        j.append(WorkDiscardedEvent(task_id=task, discarded_run=run_id, commit=head or "deadbeef"))
    if base_head is not None:
        j.append(NodeStartedEvent(node_id="land/merge", flow="land", step_id="merge", node_type="exec", task_id=task))
        j.append(NodeCompletedEvent(node_id="land/merge", task_id=task, base_head=base_head))
    if pass_landed is not None:
        j.append(PassEndedEvent(task_id=task, landed=pass_landed))
    j.append(
        RunCompletedEvent(
            run_id=run_id,
            ok=ok,
            park=TaskPark(kind="other", reason="parked") if park else None,
        )
    )


def _wave(runs: Path, wave_id: str, units: dict[str, tuple[str, str]]) -> None:
    j = EventJournal(runs / wave_id)
    j.append(RunStartedEvent(run_id=wave_id, workflow="wf", entry="wave", wave_units=list(units)))
    for task, (unit_run, arm) in units.items():
        j.append(UnitRunStartedEvent(node_id="wave/lanes", unit=task, run_id=unit_run, lane=f"lane-{task}"))
        _run(runs, unit_run, task, arm=arm, wave=wave_id)
    j.append(RunCompletedEvent(run_id=wave_id, ok=True))


def _journals(runs: Path) -> list[EventJournal]:
    return [EventJournal(d) for d in sorted(runs.iterdir())]


# ------------------------------------------------------------------ dop compare


def test_arms_are_compared_side_by_side_and_a_wave_counts_each_task_once(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _wave(runs, "20260101-0000-wave", {"T-1": ("20260101-0001-aaaa", "solo"), "T-2": ("20260101-0002-bbbb", "pair")})
    _run(runs, "20260102-0000-cccc", "T-3", arm="solo", attempts=2, cost=2.0)
    policy = PolicySpec.model_validate(POLICY)
    # the wave run and its unit runs are all listed: each unit run is still one sample
    data = compare(_journals(runs), policy=policy)
    assert (data["runs"], data["tasks"]) == (4, 3)
    seats = data["experiments"]["seats"]
    assert seats["source"] == "policy" and seats["min_samples_per_arm"] == 2
    assert seats["arms"]["solo"]["samples"] == 2 and seats["arms"]["pair"]["samples"] == 1
    assert seats["arms"]["solo"]["cost_usd"] == {"measured": 5.0, "estimated": None, "unknown": 0}
    assert seats["arms"]["solo"]["outcomes"] == {"completed": 2}
    assert seats["ready_to_decide"] is False  # pair has 1 of 2 samples
    _run(runs, "20260103-0000-dddd", "T-4", arm="pair")
    assert compare(_journals(runs), policy=policy)["experiments"]["seats"]["ready_to_decide"] is True


def test_a_tasks_runs_sum_into_one_sample(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", arm="solo", ok=False)
    _run(runs, "20260101-0001-bbbb", "T-1", arm="solo")
    arm = compare(_journals(runs))["experiments"]["seats"]["arms"]["solo"]
    assert arm["samples"] == 1 and arm["outcomes"] == {"completed": 1}  # the latest run's outcome
    assert arm["cost_usd"]["measured"] == 2.0


def test_each_task_of_a_run_counts_by_its_own_outcome(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    j = EventJournal(runs / "20260101-0000-aaaa")
    j.append(RunStartedEvent(run_id="20260101-0000-aaaa", workflow="wf", entry="build", only_task="U"))
    park = TaskPark(kind="question", reason="which API?")
    for task, outputs in [("T-1", {}), ("T-2", {"task.park": park.model_dump()})]:
        j.append(NodeStartedEvent(node_id="build/implement", flow="build", step_id="implement", node_type="agent",
                                  task_id=task, harness="claude", account="seat-a", experiment="seats", arm="solo"))
        j.append(NodeCompletedEvent(node_id="build/implement", task_id=task, outputs=outputs))
        if task == "T-1":
            j.append(PassEndedEvent(task_id=task, landed=True))
    j.append(RunCompletedEvent(run_id="20260101-0000-aaaa", ok=False, park=park, landed_tasks=["T-1"]))
    arm = compare(_journals(runs))["experiments"]["seats"]["arms"]["solo"]
    assert arm["outcomes"] == {"completed": 1, "parked": 1}


def test_unknown_cost_stays_apart_from_0(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", plan="as-written", cost=None)
    data = compare(_journals(runs))
    arm = data["experiments"]["plan"]["arms"]["as-written"]
    # no node of the arm had a cost: unknown, not $0
    assert arm["cost_usd"] == {"measured": None, "estimated": None, "unknown": 1}
    # an experiment only a workflow picks has no min_samples_per_arm: never ready to decide
    assert data["experiments"]["plan"]["source"] == "workflow"
    assert data["experiments"]["plan"]["ready_to_decide"] is False


def test_per_divides_cost_by_a_recorded_size_and_leaves_unsized_tasks_out(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", plan="reviewed", files=["a.py", "b.py", "c.py", "d.py"], cost=2.0)
    _run(runs, "20260101-0001-bbbb", "T-2", plan="reviewed", cost=5.0)
    _run(runs, "20260101-0002-cccc", "T-3", plan="as-written", cost=1.0)
    arms = compare(_journals(runs), per="plan.files")["experiments"]["plan"]["arms"]
    assert arms["reviewed"]["per"] == {"record": "plan.files", "samples": 1, "size": 4.0, "cost_usd": 0.5,
                                       "cost_usd_estimated": None, "cost_unknown": 0}
    assert arms["as-written"]["per"]["cost_usd"] is None  # nothing to divide by: unknown, not $0


def test_feedback_per_arm_and_its_causes_as_hotspots(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", arm="solo", attempts=3, wait=True)
    _run(runs, "20260101-0001-bbbb", "T-2", arm="solo")
    _run(runs, "20260101-0002-cccc", "T-3", arm="pair")
    path = tmp_path / "feedback.jsonl"
    lines = [
        FeedbackLine(ts="t", run_id="20260101-0000-aaaa", task_id="T-1", outcome="defect", defect="D1", cause="spec"),
        FeedbackLine(ts="t", run_id="20260101-0000-aaaa", task_id="T-1", outcome="defect", defect="D1", cause="review"),
        FeedbackLine(ts="t", run_id="20260101-0001-bbbb", task_id="T-2", outcome="ok"),
    ]
    path.write_text("".join(line.model_dump_json() + "\n" for line in lines))
    data = compare(_journals(runs), feedback=read_feedback(path))
    solo = data["experiments"]["seats"]["arms"]["solo"]["feedback"]
    # the later line for T-1's D1 replaces the earlier one
    assert solo == {"judged": 2, "defect_tasks": 1, "outcomes": {"defect": 1, "ok": 1}, "causes": {"review": 1}, "escaped_defect_rate": 0.5}
    pair = data["experiments"]["seats"]["arms"]["pair"]["feedback"]
    assert pair["judged"] == 0 and pair["escaped_defect_rate"] is None
    h = data["hotspots"]
    assert h["retries"] == [{"node": "build/implement", "count": 2}]
    assert h["failures"] == [{"node": "build/implement", "count": 2}]
    assert h["quota_waits"] == [{"node": "build/implement", "count": 3}]
    assert h["causes"] == [{"cause": "review", "count": 1}]
    # without a feedback file: no feedback, not zero
    assert "feedback" not in compare(_journals(runs))["experiments"]["seats"]["arms"]["solo"]


def test_an_unknown_experiment_is_an_error(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", arm="solo")
    with pytest.raises(CompareError, match="tiers"):
        compare(_journals(runs), experiment="tiers")


def test_dop_compare_takes_after_last_json_policy_and_feedback(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", arm="solo")
    _run(runs, "20260102-0000-bbbb", "T-2", arm="pair")
    _run(runs, "20260103-0000-cccc", "T-3", arm="pair")
    policy = tmp_path / "policy.yaml"
    policy.write_text(yaml.safe_dump(POLICY))
    base = ["compare", "--runs-dir", str(runs), "--policy", str(policy), "--feedback", str(tmp_path / "none.jsonl")]

    def arms(*args: str) -> dict[str, int]:
        res = runner.invoke(app, [*base, *args, "--json"])
        assert res.exit_code == 0, res.output
        return {k: v["samples"] for k, v in json.loads(res.output)["experiments"]["seats"]["arms"].items()}

    assert arms() == {"pair": 2, "solo": 1}
    assert arms("--after", "20260101-0000-aaaa") == {"pair": 2, "solo": 0}
    assert arms("--last", "1") == {"pair": 1, "solo": 0}
    text = runner.invoke(app, [*base, "seats"], env={"COLUMNS": "300"})
    assert "Experiment seats (policy) · min samples per arm 2 · not ready to decide" in text.output
    assert "  pair: 2 samples · completed 2 · $2.0000 + — · 0 unknown" in text.output
    assert "Hotspots" in text.output
    assert runner.invoke(app, [*base, "tiers"]).exit_code == 1
    assert not (tmp_path / "none.jsonl").exists()


@pytest.mark.parametrize("bad_id", ["20261223", "yesterday", ""])
def test_dop_compare_refuses_an_unreadable_after_run_id(tmp_path: Path, bad_id: str) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", arm="solo")
    res = runner.invoke(app, ["compare", "--runs-dir", str(runs), "--after", bad_id])
    assert res.exit_code == 2
    assert "--after" in res.output
    assert "is no run id" in res.output
    if bad_id:
        assert bad_id in res.output


def _started_at(runs: Path, run_id: str, ts: str) -> None:
    """Set the time of the run's first journal event."""
    path = runs / run_id / "events.jsonl"
    first, rest = path.read_text(encoding="utf-8").split("\n", 1)
    path.write_text(json.dumps({**json.loads(first), "ts": ts}) + "\n" + rest, encoding="utf-8")


def _same_minute_runs(runs: Path) -> None:
    """Three runs of one minute whose id suffixes sort opposite to their start times."""
    for run_id, task, second in [
        ("20261224-1235-f3fa", "T-1", "01"),
        ("20261224-1235-eb09", "T-2", "05"),
        ("20261224-1235-5a23", "T-3", "45"),
    ]:
        _run(runs, run_id, task, arm="solo")
        _started_at(runs, run_id, f"2026-12-24T12:35:{second}.000000Z")


def _compared_tasks(data: dict[str, Any]) -> tuple[int, int]:
    return data["runs"], data["tasks"]


def test_dop_compare_after_takes_the_runs_that_started_after_a_bound_of_the_same_minute(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _same_minute_runs(runs)
    args = ["compare", "--runs-dir", str(runs), "--after", "20261224-1235-eb09", "--json"]
    res = runner.invoke(app, args)
    assert res.exit_code == 0, res.output
    assert _compared_tasks(json.loads(res.output)) == (1, 1)
    report = json.loads(runner.invoke(app, [*args[:-3], "--after", "20261224-1235-f3fa", "--json"]).output)
    assert _compared_tasks(report) == (2, 2)


def test_dop_compare_after_takes_a_bound_from_any_runs_directory(tmp_path: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    _run(old, "20261224-1235-eb09", "T-1", arm="solo")
    _run(new, "20261225-0900-aaaa", "T-2", arm="solo")
    res = runner.invoke(
        app,
        ["compare", "--runs-dir", str(new), "--runs-dir", str(old), "--after", "20261224-1235-eb09", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert _compared_tasks(json.loads(res.output)) == (1, 1)


@pytest.mark.parametrize("journal", [None, ""])
def test_dop_compare_refuses_an_after_run_without_a_journal(tmp_path: Path, journal: str | None) -> None:
    first, second = tmp_path / "runs-a", tmp_path / "runs-b"
    _run(first, "20261224-1235-f3fa", "T-1", arm="solo")
    second.mkdir()
    if journal is not None:
        (second / "20261224-1235-eb09").mkdir()
        (second / "20261224-1235-eb09" / "events.jsonl").write_text(journal)
    res = runner.invoke(
        app,
        ["compare", "--runs-dir", str(first), "--runs-dir", str(second), "--after", "20261224-1235-eb09"],
    )
    assert res.exit_code == 2, res.output
    output = res.output.replace("\n", "")
    assert "--after 20261224-1235-eb09" in output
    assert str(first) in output
    assert str(second) in output


def _collect(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runs: Path, *args: str) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["collect.py", "--runs-dir", str(runs), "--repo", str(REPO), "--out", str(tmp_path / "out.json"),
         "--feedback", str(tmp_path / "none.jsonl"), "--burst-history", str(tmp_path / "none-history.jsonl"), *args],
    )
    _collector().main()


def test_collector_bounds_and_orders_runs_of_one_minute_by_start_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = tmp_path / "runs"
    _same_minute_runs(runs)

    def ids(*args: str) -> list[str]:
        _collect(monkeypatch, tmp_path, runs, *args)
        return [r["run_id"][-4:] for r in json.loads((tmp_path / "out.json").read_text())["runs"]]

    assert ids() == ["f3fa", "eb09", "5a23"]
    assert ids("--after", "20261224-1235-eb09") == ["5a23"]
    assert ids("--until", "20261224-1235-eb09") == ["f3fa", "eb09"]
    assert ids("--after", "20261224-1235-f3fa", "--until", "20261224-1235-eb09") == ["eb09"]


@pytest.mark.parametrize("option", ["--after", "--until"])
def test_collector_refuses_a_bound_without_a_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], option: str
) -> None:
    runs = tmp_path / "runs"
    _same_minute_runs(runs)
    with pytest.raises(SystemExit) as exc:
        _collect(monkeypatch, tmp_path, runs, option, "20261224-1235-0000")
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert f"{option} 20261224-1235-0000" in err
    assert str(runs) in err
    assert not (tmp_path / "out.json").exists()


def test_task_with_two_arms_counts_only_in_the_committing_runs_arm(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    # earlier run in as-written failed without committing; later run in reviewed landed
    _run(runs, "20260101-0000-aaaa", "T-1", plan="as-written", cost=5.0, ok=False, review_rounds=2)
    _run(runs, "20260101-0001-bbbb", "T-1", plan="reviewed", cost=2.0, ok=True, head="1111aaaa", base_head="2222bbbb",
         review_rounds=1)
    # T-2 committed & landed first in reviewed, then a later failed run in as-written did not commit
    _run(runs, "20260102-0000-cccc", "T-2", plan="reviewed", cost=3.0, ok=True, head="3333cccc", base_head="4444dddd",
         review_rounds=1)
    _run(runs, "20260102-0001-dddd", "T-2", plan="as-written", cost=7.0, ok=False, review_rounds=3)

    data = compare(_journals(runs), experiment="plan")
    exp = data["experiments"]["plan"]
    assert list(exp["arms"]) == ["reviewed"]
    reviewed = exp["arms"]["reviewed"]
    assert reviewed["samples"] == 2
    assert reviewed["tasks"] == ["T-1", "T-2"]
    # costs and review rounds from the as-written runs stay out
    assert reviewed["cost_usd"]["measured"] == 5.0
    assert reviewed["review_rounds"] == {"mean": 1.0, "max": 1}
    assert exp["left_out"] == {
        "total": 2,
        "by_reason": {"other_arm": 2},
        "runs": [
            {"run_id": "20260101-0000-aaaa", "task": "T-1", "arm": "as-written", "chosen_arm": "reviewed",
             "reason": "other_arm"},
            {"run_id": "20260102-0001-dddd", "task": "T-2", "arm": "as-written", "chosen_arm": "reviewed",
             "reason": "other_arm"},
        ],
    }
    text = render_compare(data)
    assert "  left out: 2 runs (2 other_arm)" in text


def test_task_without_committing_run_takes_latest_runs_arm_and_leaves_no_arm_out(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    # T-1 never committed in either run: latest run's arm (reviewed) wins; earlier as-written run is left out
    _run(runs, "20260101-0000-aaaa", "T-1", plan="as-written", cost=4.0, ok=False, review_rounds=2)
    _run(runs, "20260101-0001-bbbb", "T-1", plan="reviewed", cost=1.5, ok=False, review_rounds=1)
    # T-2 had an earlier run with no plan arm, then landed in reviewed even though its unit run later parked
    _run(runs, "20260102-0000-cccc", "T-2", plan=None, cost=6.0, ok=False, park=True)
    _run(runs, "20260102-0001-dddd", "T-2", plan="reviewed", cost=2.5, ok=False, park=True,
         head="5555eeee", base_head="6666ffff", pass_landed=True)

    exp = compare(_journals(runs), experiment="plan")["experiments"]["plan"]
    reviewed = exp["arms"]["reviewed"]
    assert reviewed["tasks"] == ["T-1", "T-2"]
    assert reviewed["cost_usd"]["measured"] == 4.0  # 1.5 + 2.5; 4.0 (other_arm) and 6.0 (no_arm) stay out
    assert exp["left_out"]["total"] == 2
    assert exp["left_out"]["by_reason"] == {"no_arm": 1, "other_arm": 1}
    assert {r["run_id"]: r["reason"] for r in exp["left_out"]["runs"]} == {
        "20260101-0000-aaaa": "other_arm",
        "20260102-0000-cccc": "no_arm",
    }


def test_commit_tier_priority_and_discarded_lane_commits(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    # T-1: Run 1 landed (tier 3, reviewed); Run 2 only made an unlanded lane commit (tier 2, as-written) -> reviewed wins
    _run(runs, "20260101-0000-aaaa", "T-1", plan="reviewed", cost=2.0, ok=True, head="1111", base_head="2222")
    _run(runs, "20260101-0001-bbbb", "T-1", plan="as-written", cost=9.0, ok=False, head="3333")
    # T-2: Run 1 made a lane commit that was later discarded -> tier 0; Run 2 failed in as-written -> latest (as-written) wins
    _run(runs, "20260102-0000-cccc", "T-2", plan="reviewed", cost=8.0, ok=False, head="4444", discarded=True)
    _run(runs, "20260102-0001-dddd", "T-2", plan="as-written", cost=1.0, ok=False)

    exp = compare(_journals(runs), experiment="plan")["experiments"]["plan"]
    assert exp["arms"]["reviewed"]["tasks"] == ["T-1"]
    assert exp["arms"]["reviewed"]["cost_usd"]["measured"] == 2.0
    assert exp["arms"]["as-written"]["tasks"] == ["T-2"]
    assert exp["arms"]["as-written"]["cost_usd"]["measured"] == 1.0
    assert exp["left_out"]["total"] == 2


def test_wave_board_transitions_do_not_appear_as_left_out_runs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    wave_id = "20260101-0000-wave"
    unit_id = "20260101-0001-aaaa"
    j = EventJournal(runs / wave_id)
    j.append(RunStartedEvent(run_id=wave_id, workflow="wf", entry="wave", wave_units=["T-1"]))
    j.append(UnitRunStartedEvent(node_id="wave/lanes", unit="T-1", run_id=unit_id, lane="lane-T-1"))
    j.append(BoardTransitionEvent(task_id="T-1", task_event="start", status="In Progress", ok=True))
    _run(runs, unit_id, "T-1", plan="reviewed", cost=2.0, wave=wave_id, head="aaaa", base_head="bbbb")
    j.append(RunCompletedEvent(run_id=wave_id, ok=True))

    data = compare(_journals(runs), experiment="plan")
    assert data["tasks"] == 1
    assert data["experiments"]["plan"]["left_out"] == {"total": 0, "by_reason": {}, "runs": []}


# ------------------------------------------------------------------ evaluate-wave collector


def _collector() -> ModuleType:
    path = REPO / ".claude" / "skills" / "evaluate-wave" / "scripts" / "collect.py"
    spec = importlib.util.spec_from_file_location("evaluate_wave_collect_pdca", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_collector_reads_feedback_and_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    _run(runs, "20260101-0000-aaaa", "T-1", plan="reviewed")
    feedback = tmp_path / "feedback.jsonl"
    feedback.write_text(FeedbackLine(ts="t", run_id="20260101-0000-aaaa", task_id="T-1", outcome="defect",
                                     defect="D1", cause="wiring").model_dump_json() + "\n")
    collect = _collector()
    monkeypatch.setattr("sys.argv", [
        "collect.py", "--runs-dir", str(runs), "--repo", str(REPO), "--workflow", str(tmp_path / "none.yaml"),
        "--feedback", str(feedback), "--policy", str(tmp_path / "none-policy.yaml"),
    ])
    monkeypatch.setattr(collect, "_load_optional_policy", lambda path: None)
    collect.main()
    out = json.loads(capsys.readouterr().out)
    [task] = out["runs"][0]["tasks"]
    assert task["experiments"] == {"plan": "reviewed"}
    assert [v["defect"] for v in task["feedback"]] == ["D1"]
    assert out["feedback"] == {"path": str(feedback), "exists": True}
    reviewed = out["compare"]["experiments"]["plan"]["arms"]["reviewed"]
    assert reviewed["feedback"]["causes"] == {"wiring": 1}
    assert "pdca" not in out


def test_fixed_and_rejected_findings_are_counted_apart_per_arm(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    for n, (task, arm, verdicts) in enumerate(
        [
            ("T-1", "solo", ["fixed", "fixed", "rejected"]),
            ("T-2", "solo", ["fixed"]),
            ("T-3", "pair", ["rejected", "rejected"]),
        ]
    ):
        j = EventJournal(runs / f"20260101-000{n}-aaaa")
        j.append(RunStartedEvent(run_id=f"20260101-000{n}-aaaa", workflow="wf", entry="build", only_task=task))
        findings = [{"id": f"F{i}", "body": "b", "severity": "low"} for i in range(len(verdicts))]
        answers = [{"id": f"F{i}", "verdict": v} for i, v in enumerate(verdicts)]
        for step, outputs in [("review", {"review.findings": findings}), ("implement", {"implement.verdicts": answers})]:
            j.append(NodeStartedEvent(node_id=f"build/{step}", flow="build", step_id=step, node_type="agent",
                                      task_id=task, harness="claude", account="seat-a", experiment="seats", arm=arm))
            j.append(NodeCompletedEvent(node_id=f"build/{step}", task_id=task, outputs=outputs))
        j.append(RunCompletedEvent(run_id=f"20260101-000{n}-aaaa", ok=True))
    arms = compare(_journals(runs))["experiments"]["seats"]["arms"]
    assert arms["solo"]["findings"] == {"fixed": 3, "rejected": 1}
    assert arms["pair"]["findings"] == {"fixed": 0, "rejected": 2}
