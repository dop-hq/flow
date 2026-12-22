"""`dop expectations` measures each expected metric for the wave: journal metrics from the wave run and
its unit runs, collector metrics from the collector's summary, plugin figures called with the wave."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_expectations import commit, expectation_text, git, write
from typer.testing import CliRunner

from dopflow import cli, measures
from dopflow.cli import app
from dopflow.expectations import expectations_dir, load_expectations, resolve_wave
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunStartedEvent,
)
from dopflow.measures import Measurer, Wave, judge, wave_of

runner = CliRunner()
HOUR = 3_600_000
WAVE = "20261218-1000-aaaa"


def _node(j: EventJournal, task: str, node: str, *, ms: int, outputs: dict[str, Any] | None = None, attempt: int = 1) -> None:
    flow, step = node.split("/")
    j.append(NodeStartedEvent(node_id=node, flow=flow, step_id=step, module=step, node_type="exec", task_id=task, attempt=attempt))
    j.append(NodeCompletedEvent(node_id=node, task_id=task, duration_ms=ms, outputs=outputs or {}))


def _unit(runs: Path, run_id: str, task: str, *, arm: str, files: int, gate_reds: int, base: str) -> None:
    j = EventJournal(runs / run_id)
    j.append(RunStartedEvent(run_id=run_id, workflow="wf", entry="unit", only_task=task, wave_run=WAVE, base_commit=base,
                             recorded_outputs=["plan.files"]))
    _node(j, task, "unit/plan", ms=HOUR // 4, outputs={"experiment.plan": arm, "plan.files": [f"f{i}" for i in range(files)]})
    for attempt in range(1, gate_reds + 2):
        red = attempt <= gate_reds
        found = [{"file": "lane-gate", "line": 1, "severity": "high", "body": "red"}] if red else []
        _node(j, task, "unit/lane-gate", ms=HOUR // 2, outputs={"gate.findings": found}, attempt=attempt)
    _node(j, task, "unit/integration-gate", ms=HOUR, outputs={"gate.findings": []})
    _node(j, task, "unit/review", ms=HOUR // 4, outputs={"review.findings": [{"severity": "low", "body": "x"}, {"severity": "medium", "body": "y"}]})
    j.append(RunCompletedEvent(run_id=run_id, ok=True))


def _wave(runs: Path, base: str) -> EventJournal:
    j = EventJournal(runs / WAVE)
    j.append(RunStartedEvent(run_id=WAVE, workflow="wf", entry="wave", base_commit=base, wave_units=["TASK-1", "TASK-2"]))
    j.append(UnitRunStartedEvent(node_id="wave/lanes", unit="TASK-1", run_id="20261218-1001-bbbb", lane="lane-TASK-1"))
    j.append(UnitRunStartedEvent(node_id="wave/lanes", unit="TASK-2", run_id="20261218-1002-cccc", lane="lane-TASK-2"))
    _unit(runs, "20261218-1001-bbbb", "TASK-1", arm="one-agent", files=4, gate_reds=1, base=base)
    _unit(runs, "20261218-1002-cccc", "TASK-2", arm="reviewed", files=2, gate_reds=0, base=base)
    _node(j, WAVE, "wave/wave-verify", ms=HOUR * 2)
    j.append(RunCompletedEvent(run_id=WAVE, ok=True))
    return j


def _measurer(tmp_path: Path, summary: dict[str, Any] | None = None) -> Measurer:
    runs = tmp_path / "runs"
    journal = _wave(runs, "abc")
    return Measurer(tmp_path, wave_of(journal, runs, "abc", None), journal, summary)


def _measure(m: Measurer, **expect: Any) -> dict[str, Any]:
    return m.measure({"direction": "down", **expect})


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("node.unit/lane-gate.hours", 1.5),  # two attempts of TASK-1, one of TASK-2
        ("node.unit/*-gate.hours", 3.5),  # the glob takes the integration gates too
        ("node.unit/lane-gate.attempts", 3.0),
        ("node.unit/lane-gate.red", 1.0),
        ("node.unit/review.findings", 4.0),
        ("node.unit/review.findings.low", 2.0),
        ("node.wave/wave-verify.hours", 2.0),  # the wave's own steps count
        ("tasks.count", 2.0),  # the wave's own steps are no task
        ("record.plan.files", 6.0),  # a list counts by its length
    ],
)
def test_journal_metrics_read_the_wave_and_its_unit_runs(tmp_path: Path, metric: str, value: float) -> None:
    got = _measure(_measurer(tmp_path), metric=metric)
    assert (got["value"], got["source"], got["reason"]) == (pytest.approx(value), "journal", None)


def test_a_task_the_wave_ran_again_counts_once_with_its_last_record(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    journal = _wave(runs, "abc")
    journal.append(UnitRunStartedEvent(node_id="wave/lanes", unit="TASK-2", run_id="20261218-1003-dddd", lane="lane-TASK-2"))
    _unit(runs, "20261218-1003-dddd", "TASK-2", arm="reviewed", files=3, gate_reds=0, base="abc")
    m = Measurer(tmp_path, wave_of(journal, runs, "abc", None), journal, None)
    assert _measure(m, metric="tasks.count")["value"] == 2.0
    assert _measure(m, metric="record.plan.files")["value"] == 7.0  # TASK-1's 4 and TASK-2's last 3
    assert _measure(m, metric="node.unit/lane-gate.attempts")["value"] == 4.0  # every run's attempts count


def test_arm_narrows_to_the_tasks_of_one_arm_and_per_divides(tmp_path: Path) -> None:
    m = _measurer(tmp_path)
    got = _measure(m, metric="node.unit/lane-gate.hours", per="record.plan.files", arm="plan=one-agent")
    assert got["value"] == pytest.approx(1.0 / 4)
    assert _measure(m, metric="tasks.count", arm="plan=as-written")["reason"] == "no task of the wave ran in arm plan=as-written"


def test_a_value_no_source_gives_is_none_with_its_reason(tmp_path: Path) -> None:
    m = _measurer(tmp_path)
    assert _measure(m, metric="node.unit/escalate.hours")["reason"] == "no node matching unit/escalate ran in the wave"
    assert _measure(m, metric="record.plan.tier")["reason"] == "no task recorded the output plan.tier"
    assert _measure(m, metric="cost_total_usd")["reason"] == "no collector summary given (--summary)"
    assert _measure(m, metric="tasks.count", per="record.nothing")["value"] is None


def test_collector_metrics_come_from_the_summary(tmp_path: Path) -> None:
    m = _measurer(tmp_path, {"cost_total_usd": 12.5, "lane_bound_hits": {"push_commands": 0}})
    assert _measure(m, metric="cost_total_usd")["value"] == 12.5
    assert _measure(m, metric="lane_bound_hits.push_commands")["value"] == 0.0


def test_a_plugin_figure_is_called_with_the_wave_and_its_failure_is_a_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Wave] = []

    def good(repo: Path, wave: Wave) -> float:
        seen.append(wave)
        return 7

    def bad(repo: Path, wave: Wave) -> float:
        raise RuntimeError("no run records in the window")

    class Ep:
        def __init__(self, name: str, fn: Any) -> None:
            self.name, self.fn = name, fn

        def load(self) -> Any:
            return self.fn

    monkeypatch.setattr(measures, "plugin_metrics", lambda: {"good": Ep("good", good), "bad": Ep("bad", bad), "none": Ep("none", lambda r, w: None)})
    m = _measurer(tmp_path)
    assert (_measure(m, metric="good")["value"], _measure(m, metric="good")["source"]) == (7.0, "plugin")
    assert len(seen) == 1 and seen[0].run_id == WAVE and seen[0].base_commit == "abc"  # called once per name
    assert _measure(m, metric="bad")["reason"] == "RuntimeError: no run records in the window"
    assert _measure(m, metric="none")["reason"] == "none gave no number for this wave"


@pytest.mark.parametrize(
    ("expect", "value", "reached", "trend"),
    [
        ({"direction": "down", "bound": 8.0, "baseline": 10.7}, 7.6, True, "better"),
        ({"direction": "down", "baseline": 10.7}, 11.0, None, "worse"),
        ({"direction": "up", "bound": 0.33, "baseline": 0.14}, 0.2, False, "better"),
        ({"direction": "hold", "bound": 1.63, "baseline": 1.43}, 1.5, True, None),  # a guard rail may move inside its bound
        ({"direction": "hold", "bound": 0}, 1.0, False, None),
        ({"direction": "down", "bound": 1}, None, None, None),
        ({"direction": "down", "baseline": 0.88}, 0.8810, None, "same"),  # the baseline written rounded
        ({"direction": "down", "baseline": 0}, 0.0, None, "same"),
    ],
)
def test_each_value_is_compared_with_bound_and_baseline(expect: dict[str, Any], value: float | None, reached: bool | None, trend: str | None) -> None:
    assert judge(expect, value) == {"reached": reached, "trend": trend}


# ------------------------------------------------------------------ schema


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, "init", {"README": "x", ".gitignore": ".dopflow/runs/\n"})
    return r


@pytest.mark.parametrize(
    ("expects", "field"),
    [
        ([{"metric": "cost_total_usd", "direction": "hold"}], "expects[0]"),  # a guard rail needs its ceiling
        ([{"metric": "cost_total_usd", "arm": "plan=one-agent", "direction": "down"}], "expects[0]"),
        ([{"metric": "tasks.count", "arm": "one-agent", "direction": "down"}], "expects[0]"),
        ([{"metric": "tasks.count", "per": "vibes", "direction": "down"}], "expects[0].per"),
        ([{"metric": "node.unit/review.speed", "direction": "down"}], "expects[0].metric"),
    ],
)
def test_a_malformed_expects_entry_is_named(repo: Path, expects: list[dict[str, Any]], field: str) -> None:
    write(repo, "exp-001.md", expectation_text(expects=expects))
    found = load_expectations(expectations_dir(repo))[1]
    assert field in {p.field for p in found}


def test_journal_metrics_validate_by_their_form(repo: Path) -> None:
    write(repo, "exp-001.md", expectation_text(expects=[
        {"metric": "node.unit/*-gate*.hours", "direction": "down", "baseline": 28.1},
        {"metric": "tasks.cost_usd", "per": "record.plan.files", "arm": "plan=one-agent", "direction": "down"},
        {"metric": "node.unit/review.findings.high", "direction": "hold", "bound": 0},
    ]))
    assert load_expectations(expectations_dir(repo))[1] == []


# ------------------------------------------------------------------ dop expectations


def test_dop_expectations_carries_the_values_of_the_open_expectations(repo: Path, tmp_path: Path) -> None:
    base = commit(repo, "exp", {".dopflow/expectations/exp-001.md": expectation_text(expects=[
        {"metric": "node.unit/lane-gate.hours", "direction": "down", "baseline": 2.0},
        {"metric": "cost_total_usd", "direction": "hold", "bound": 20},
    ])})
    runs = tmp_path / "runs"
    _wave(runs, base)
    [entry] = resolve_wave(repo, runs, WAVE)["open"]
    first = entry["expects"][0]
    assert (first["value"], first["trend"]) == (pytest.approx(1.5), "better")
    assert entry["expects"][1]["reason"] == "no collector summary given (--summary)"

    summary = tmp_path / "collect.json"
    summary.write_text(json.dumps({"summary": {"cost_total_usd": 25.0}}), encoding="utf-8")
    out = runner.invoke(app, ["expectations", WAVE, "--runs-dir", str(runs), "--repo", str(repo), "--summary", str(summary), "--json"])
    assert out.exit_code == 0, out.output
    held = json.loads(out.output)["open"][0]["expects"][1]
    assert (held["value"], held["source"], held["reached"]) == (25.0, "collector", False)

    text = runner.invoke(app, ["expectations", WAVE, "--runs-dir", str(runs), "--repo", str(repo)])
    assert "node.unit/lane-gate.hours down: 1.5 (journal) · better than 2" in text.output
    same = {"metric": "tasks.count", "direction": "down", "baseline": 2, "value": 2.0, "source": "journal", "reason": None, "reached": None, "trend": "same"}
    assert cli._expect_text(same) == "tasks.count down: 2 (journal) · same as 2"
