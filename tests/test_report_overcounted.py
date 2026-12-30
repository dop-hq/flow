"""`dop report` and `dop compare` mark resumed attempts that an older adapter counted too high."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.compare import compare, render_compare
from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
)
from dopflow.report import build_report, render_report

runner = CliRunner()


def _pass(journal: EventJournal, contract: str | None, *, harness: str = "agy", session: str = "s-1") -> None:
    """One pass of a run: a session over three attempts."""
    journal.append(RunStartedEvent(run_id=journal.run_id, workflow="w", entry="build"))
    for attempt, tokens in ((1, 100), (2, 250), (3, 400)):
        journal.append(
            NodeStartedEvent(
                node_id="build.implement", flow="build", step_id="implement", node_type="agent", task_id="T-1",
                attempt=attempt, harness=harness, model="m", adapter_contract=contract,
            )
        )
        journal.append(SessionBoundEvent(node_id="build.implement", task_id="T-1", session_id=session))
        journal.append(NodeCompletedEvent(node_id="build.implement", task_id="T-1", tokens=tokens))
    journal.append(RunCompletedEvent(run_id=journal.run_id, ok=True))


def _run(runs: Path, contract: str | None, *, harness: str = "agy", run_id: str = "r1") -> EventJournal:
    journal = EventJournal(runs / run_id)
    (runs / run_id).mkdir(parents=True)
    _pass(journal, contract, harness=harness)
    return journal


@pytest.mark.parametrize("contract", [None, "4.13"])
def test_resumed_attempts_of_an_older_adapter_are_marked(tmp_path: Path, contract: str | None) -> None:
    report = build_report(_run(tmp_path, contract))
    assert report["tasks"][0]["overcounted"] == [{"node": "build.implement", "attempts": [2, 3]}]
    assert report["overcounted_attempts"] == 2
    assert report["tokens"]["total"] == 750  # the journaled figures stay
    text = render_report(report)
    assert "counted too high: 2 resumed attempts" in text.splitlines()[0]
    assert "build.implement attempt 2, 3 booked" in text


@pytest.mark.parametrize(("contract", "harness"), [("4.14", "agy"), (None, "claude")])
def test_attempts_counted_once_are_not_marked(tmp_path: Path, contract: str | None, harness: str) -> None:
    report = build_report(_run(tmp_path, contract, harness=harness))
    assert report["overcounted_attempts"] == 0
    assert "counted too high" not in render_report(report)


def test_each_pass_of_a_run_counts_its_own_resumed_attempts(tmp_path: Path) -> None:
    """A second pass of a completed run numbers its attempts from 1 again."""
    journal = _run(tmp_path, None)
    _pass(journal, None, session="s-2")
    report = build_report(journal)
    assert report["tasks"][0]["overcounted"] == [{"node": "build.implement", "attempts": [2, 3, 2, 3]}]
    assert report["overcounted_attempts"] == 4


def test_compare_marks_them(tmp_path: Path) -> None:
    journal = _run(tmp_path, None)
    data = compare([journal])
    assert data["overcounted_attempts"] == 2
    assert "counted too high: 2 resumed attempts" in render_compare(data).splitlines()[0]
    res = runner.invoke(app, ["compare", "--runs-dir", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["overcounted_attempts"] == 2


def test_an_attempt_with_a_limit_wait_inside_it_is_marked_once(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "r-wait")
    (tmp_path / "r-wait").mkdir(parents=True)
    journal.append(RunStartedEvent(run_id="r-wait", workflow="w", entry="build"))
    journal.append(
        NodeStartedEvent(
            node_id="build.implement", flow="build", step_id="implement", node_type="agent", task_id="T-1",
            attempt=1, harness="agy", model="m", adapter_contract="4.12",
        )
    )
    journal.append(SessionBoundEvent(node_id="build.implement", task_id="T-1", session_id="s-1"))
    journal.append(NodeCompletedEvent(node_id="build.implement", task_id="T-1", tokens=100))
    # Attempt 2 hits a limit wait, then resumes and completes under the same attempt number
    journal.append(
        NodeStartedEvent(
            node_id="build.implement", flow="build", step_id="implement", node_type="agent", task_id="T-1",
            attempt=2, harness="agy", model="m", adapter_contract="4.12",
        )
    )
    journal.append(SessionBoundEvent(node_id="build.implement", task_id="T-1", session_id="s-1"))
    journal.append(NodeWaitingEvent(node_id="build.implement", task_id="T-1", reason="quota", tokens=150))
    journal.append(
        NodeStartedEvent(
            node_id="build.implement", flow="build", step_id="implement", node_type="agent", task_id="T-1",
            attempt=2, harness="agy", model="m", adapter_contract="4.12",
        )
    )
    journal.append(SessionBoundEvent(node_id="build.implement", task_id="T-1", session_id="s-1"))
    journal.append(NodeCompletedEvent(node_id="build.implement", task_id="T-1", tokens=200))
    journal.append(RunCompletedEvent(run_id="r-wait", ok=True))

    report = build_report(journal)
    assert report["tasks"][0]["overcounted"] == [{"node": "build.implement", "attempts": [2]}]
    assert report["overcounted_attempts"] == 1
