"""A resume that goes through an ended findings loop again keeps the findings of the node's last
attempt: it journals no second `loop_ended`, and a journal that holds one reads as if it did not."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from test_resume_when import Died, Script, _out, _run, _workflow

from dopflow.engine import ExecResult, StepEngine
from dopflow.findings_store import collect_from_journal
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    list_run_journals,
    reconstruct_state,
)
from dopflow.report import build_report
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

F9 = {"id": "F9", "file": "a.py", "line": 1, "severity": "low", "body": "nit"}
HIGH = {"id": "F1", "file": "a.py", "line": 2, "severity": "high", "body": "hole"}


def _wf() -> WorkflowSpec:
    """Two reviews in a row: `rev` ends its loop on a low finding, `sec` sends the task back."""
    return _workflow(
        {
            "impl": {"type": "exec", "cmd": "impl"},
            "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]},
            "sec": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
            "commit": {"type": "exec", "cmd": "commit"},
        },
        {
            "build": [
                {"use": "impl"},
                {"use": "rev", "on_findings": {"goto": "impl", "min_severity": "medium", "max": 2}},
                {"use": "sec", "on_findings": {"goto": "impl", "max": 2}},
                {"use": "commit"},
            ]
        },
    )


def _script() -> Script:
    return Script(
        rev=[ExecResult(0, stdout=_out(review__findings=[F9])), ExecResult(0, stdout=_out(review__findings=[]))],
        sec=[ExecResult(0, stdout=_out(security__findings=[HIGH])), ExecResult(0, stdout=_out(security__findings=[]))],
        commit=[Died, ExecResult(0)],
    )


def _journal(tmp_path: Path) -> EventJournal:
    (journal,) = list_run_journals(tmp_path / "runs")
    return journal


def _ends(journal: EventJournal) -> list[tuple[str, int]]:
    return [(e.node_id, e.attempt) for e in journal.read_events() if isinstance(e, LoopEndedEvent)]


def _tasks() -> FakeTaskProvider:
    return FakeTaskProvider([{"id": "T-1", "title": "T-1", "status": "ready"}])


def test_a_resume_journals_no_second_loop_end_and_lists_no_fixed_finding(tmp_path: Path) -> None:
    tasks, execs = _tasks(), _script()
    with pytest.raises(Died):
        _run(_wf(), tmp_path, execs=execs, tasks=tasks)
    assert _ends(_journal(tmp_path)) == [("build/rev", 1)]

    outcome = _run(_wf(), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _ends(journal) == [("build/rev", 1)]
    state = journal.reconstruct()
    assert state.open_findings == 0
    assert not any(state.residual_by_node.values())
    assert collect_from_journal(journal, severities=None, nodes=None) == []
    assert build_report(journal)["tasks"][0]["open_findings"] == 0
    assert not any("no review loop acted on" in body for _, body in tasks.comments)


def test_a_resume_journals_a_loop_end_the_journal_lacks(tmp_path: Path) -> None:
    execs = _script()
    with pytest.raises(Died):
        _run(_wf(), tmp_path, execs=execs)
    # the run stopped between the end of the review and its `loop_ended`
    path = _journal(tmp_path).events_path
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    cut = next(i for i, line in enumerate(lines) if '"loop_ended"' in line)
    path.write_text("".join(lines[:cut]), encoding="utf-8")
    execs = Script(
        sec=[ExecResult(0, stdout=_out(security__findings=[]))],
    )

    outcome = _run(_wf(), tmp_path, execs=execs)

    assert outcome.ok, outcome.error
    assert _ends(_journal(tmp_path)) == [("build/rev", 1)]
    assert outcome.state.open_findings == 1


def _attempt(n: int, findings: list[dict[str, Any]]) -> list[JournalEvent]:
    return [
        NodeStartedEvent(node_id="b/review", task_id="T-1", flow="b", step_id="review", node_type="agent", attempt=n),
        NodeCompletedEvent(node_id="b/review", task_id="T-1", outputs={"review.findings": findings}),
    ]


def _ended(n: int, findings: list[dict[str, Any]]) -> LoopEndedEvent:
    return LoopEndedEvent(
        node_id="b/review", task_id="T-1", flow="b", step_id="review", attempt=n,
        reason="no_blocking", outcome="pass", residual="note", open_findings=findings,
    )


@pytest.mark.parametrize("last", [[], [{**F9, "id": "F11", "body": "new"}]], ids=["clean", "other-finding"])
def test_a_repeated_loop_end_of_an_older_attempt_changes_no_findings(
    tmp_path: Path, last: list[dict[str, Any]]
) -> None:
    events = [*_attempt(3, [F9]), _ended(3, [F9]), *_attempt(4, last)]
    if last:
        events.append(_ended(4, last))
    events.append(_ended(3, [F9]))
    journal = EventJournal(tmp_path / "20261227-1827-f65c")
    for ev in events:
        journal.append(ev)
    bodies = [f["body"] for f in last]

    state = reconstruct_state(events)

    assert [f["body"] for found in state.open_findings_by_node.values() for f in found] == bodies
    assert [f["body"] for found in state.residual_by_node.values() for f in found] == bodies
    assert [f.body for f in collect_from_journal(journal, severities=None, nodes=None)] == bodies
    report = build_report(journal)["tasks"][0]
    assert report["open_findings"] == len(bodies)


MEDIUM = {"id": "F2", "file": "a.py", "line": 3, "severity": "medium", "body": "gap"}


def _one_review(*, min_severity: str = "medium", exhausted: str = "pass", residual: str = "note") -> WorkflowSpec:
    return _workflow(
        {
            "impl": {"type": "exec", "cmd": "impl"},
            "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"], "residual_findings": residual},
            "commit": {"type": "exec", "cmd": "commit"},
        },
        {
            "build": [
                {"use": "impl"},
                {
                    "use": "rev",
                    "on_findings": {
                        "goto": "impl", "min_severity": min_severity, "max": 1, "exhausted": exhausted,
                    },
                },
                {"use": "commit"},
            ]
        },
    )


def _reviews(*rounds: list[dict[str, Any]]) -> Script:
    """The review delivers `rounds` in order; the run stops in the commit twice."""
    return Script(
        rev=[ExecResult(0, stdout=_out(review__findings=r)) for r in rounds],
        commit=[Died, Died, ExecResult(0)],
    )


def _decisions(journal: EventJournal) -> list[tuple[int, str, str, str]]:
    return [
        (e.attempt, e.reason, e.outcome, e.residual)
        for e in journal.read_events()
        if isinstance(e, LoopEndedEvent)
    ]


def _shown(journal: EventJournal) -> tuple[int, str, str, int]:
    """Attempt, reason, outcome and open findings of the loop end `dop report` shows."""
    (task,) = build_report(journal)["tasks"]
    (d,) = task["loop_decisions"]
    assert d["decision"] == "loop_ended"
    return d["attempt"], d["reason"], d["outcome"], task["open_findings"]


def _stop(wf: WorkflowSpec, tmp_path: Path, execs: Script, tasks: FakeTaskProvider) -> EventJournal:
    with pytest.raises(Died):
        _run(wf, tmp_path, execs=execs, tasks=tasks)
    return _journal(tmp_path)


def _notes(tasks: FakeTaskProvider) -> list[str]:
    return [body for _, body in tasks.comments if "no review loop acted on" in body]


@pytest.mark.parametrize("before,after,posted", [("ignore", "note", 1), ("note", "ignore", 0)])
def test_a_resume_journals_the_residual_setting_an_edit_changes(
    tmp_path: Path, before: str, after: str, posted: int
) -> None:
    tasks, execs = _tasks(), _reviews([F9])
    _stop(_one_review(residual=before), tmp_path, execs, tasks)
    _stop(_one_review(residual=after), tmp_path, execs, tasks)
    # without a further edit the journal holds what the resume decides
    outcome = _run(_one_review(residual=after), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    assert _decisions(_journal(tmp_path)) == [
        (1, "no_blocking", "pass", before),
        (1, "no_blocking", "pass", after),
    ]
    assert len(_notes(tasks)) == posted


def test_a_resume_journals_the_outcome_an_edit_changes(tmp_path: Path) -> None:
    tasks, execs = _tasks(), _reviews([HIGH])
    _stop(_one_review(), tmp_path, execs, tasks)

    outcome = _run(_one_review(exhausted="fail"), tmp_path, execs=execs, tasks=tasks)

    assert not outcome.ok
    journal = _journal(tmp_path)
    assert _decisions(journal) == [(2, "max", "pass", "note"), (2, "max", "fail", "note")]
    assert _shown(journal) == (2, "max", "fail", 1)


@pytest.mark.parametrize("second", [[F9], []], ids=["residual", "clean"])
def test_an_edit_taken_back_journals_the_later_attempts_end_again(
    tmp_path: Path, second: list[dict[str, Any]]
) -> None:
    tasks, execs = _tasks(), _reviews([MEDIUM], second)
    _stop(_one_review(), tmp_path, execs, tasks)

    journal = _stop(_one_review(min_severity="high"), tmp_path, execs, tasks)

    assert _shown(journal) == (1, "no_blocking", "pass", 1)
    assert journal.reconstruct().open_findings == 1

    outcome = _run(_one_review(), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _shown(journal) == (2, "no_blocking", "pass", len(second))
    assert journal.reconstruct().open_findings == len(second)
    assert [f.body for f in collect_from_journal(journal, severities=None, nodes=None)] == [
        f["body"] for f in second
    ]
    assert len(_notes(tasks)) == len(second)
    assert not any(MEDIUM["body"] in body for body in _notes(tasks))


def test_an_edit_that_sent_an_ended_attempt_back_can_be_taken_back(tmp_path: Path) -> None:
    tasks, execs = _tasks(), _reviews([MEDIUM], [])
    _stop(_one_review(min_severity="high"), tmp_path, execs, tasks)
    _stop(_one_review(), tmp_path, execs, tasks)

    outcome = _run(_one_review(min_severity="high"), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _shown(journal) == (1, "no_blocking", "pass", 1)
    assert journal.reconstruct().open_findings == 1
    assert len(_notes(tasks)) == 1


@pytest.mark.parametrize("second", [[F9], []], ids=["residual", "clean"])
def test_an_edit_made_again_after_it_was_taken_back_journals_its_end_again(
    tmp_path: Path, second: list[dict[str, Any]]
) -> None:
    tasks = _tasks()
    execs = Script(
        rev=[ExecResult(0, stdout=_out(review__findings=r)) for r in ([MEDIUM], second)],
        commit=[Died, Died, Died, ExecResult(0)],
    )
    _stop(_one_review(), tmp_path, execs, tasks)
    _stop(_one_review(min_severity="high"), tmp_path, execs, tasks)
    _stop(_one_review(), tmp_path, execs, tasks)

    outcome = _run(_one_review(min_severity="high"), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _shown(journal) == (1, "no_blocking", "pass", 1)
    assert journal.reconstruct().open_findings == 1
    assert [f.body for f in collect_from_journal(journal, severities=None, nodes=None)] == [MEDIUM["body"]]
    (note,) = _notes(tasks)
    assert MEDIUM["body"] in note


def _two_loops(min_severity: str) -> WorkflowSpec:
    """Two findings loops in one flow: `rev` and `sec` each send the task back to `impl`."""
    return _workflow(
        {
            "impl": {"type": "exec", "cmd": "impl"},
            "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"], "residual_findings": "note"},
            "sec": {"type": "exec", "cmd": "sec", "outputs": ["security.findings"]},
            "commit": {"type": "exec", "cmd": "commit"},
        },
        {
            "build": [
                {"use": "impl"},
                {"use": "rev", "on_findings": {"goto": "impl", "min_severity": min_severity, "max": 3}},
                {"use": "sec", "on_findings": {"goto": "impl", "max": 2}},
                {"use": "commit"},
            ]
        },
    )


@pytest.mark.parametrize(
    "second,third",
    [([], []), ([F9], []), ([], [F9]), ([F9], [F9])],
    ids=["clean", "second-low", "third-low", "both-low"],
)
def test_an_edit_in_a_flow_with_two_loops_shows_the_last_decision_and_journals_it_once(
    tmp_path: Path, second: list[dict[str, Any]], third: list[dict[str, Any]]
) -> None:
    tasks = _tasks()
    execs = Script(
        rev=[ExecResult(0, stdout=_out(review__findings=r)) for r in ([MEDIUM], second, third)],
        sec=[ExecResult(0, stdout=_out(security__findings=s)) for s in ([HIGH], [])],
        commit=[Died, Died, Died, ExecResult(0)],
    )
    _stop(_two_loops("medium"), tmp_path, execs, tasks)
    journal = _stop(_two_loops("high"), tmp_path, execs, tasks)  # the only edit
    # under the edit the resume passes rev attempt 1 and, sent back by sec, ends on attempt 2
    assert journal.reconstruct().open_findings == len(second)
    decided = _decisions(journal)

    journal = _stop(_two_loops("high"), tmp_path, execs, tasks)
    assert _decisions(journal) == decided
    outcome = _run(_two_loops("high"), tmp_path, execs=execs, tasks=tasks)

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _decisions(journal) == decided
    assert journal.reconstruct().open_findings == len(second)
    assert build_report(journal)["tasks"][0]["open_findings"] == len(second)
    assert [f.body for f in collect_from_journal(journal, severities=None, nodes=None)] == [
        f["body"] for f in second
    ]
    assert len(_notes(tasks)) == len(second)
    assert not any(MEDIUM["body"] in body for body in _notes(tasks))


@pytest.mark.parametrize("second", [[F9], [F9, {**F9, "id": "F11"}]], ids=["same", "more"])
def test_a_second_pass_of_a_completed_run_counts_the_findings_it_leaves_open(
    tmp_path: Path, second: list[dict[str, Any]]
) -> None:
    wf = _workflow(
        {"rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"]}},
        {"build": [{"use": "rev", "on_findings": {"goto": "rev", "min_severity": "medium", "max": 2}}]},
    )
    execs = Script(
        rev=[ExecResult(0, stdout=_out(review__findings=[F9])), ExecResult(0, stdout=_out(review__findings=second))]
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"), exec_runner=execs
    )
    first = asyncio.run(engine.run(only_task="T-1"))

    outcome = asyncio.run(engine.run(only_task="T-1", run_id=first.run_id))

    assert outcome.ok, outcome.error
    assert _ends(_journal(tmp_path)) == [("build/rev", 1), ("build/rev", 1)]
    assert outcome.state.open_findings == len(second)
    assert _journal(tmp_path).reconstruct().open_findings == len(second)


@pytest.mark.parametrize("dies_in", ["rev", "aft"])
def test_a_resumed_second_pass_replays_nothing_of_the_first(tmp_path: Path, dies_in: str) -> None:
    wf = _workflow(
        {
            "rev": {"type": "exec", "cmd": "rev", "outputs": ["review.findings"], "residual_findings": "note"},
            "aft": {"type": "exec", "cmd": "aft"},
        },
        {
            "build": [
                {"use": "rev", "on_findings": {"goto": "rev", "min_severity": "medium", "max": 2}},
                {"use": "aft"},
            ]
        },
    )
    clean = ExecResult(0, stdout=_out(review__findings=[]))
    revs: list[Any] = [ExecResult(0, stdout=_out(review__findings=[F9])), clean]
    afts: list[Any] = [ExecResult(0), ExecResult(0)]
    if dies_in == "rev":
        revs.insert(1, Died)
    else:
        afts.insert(1, Died)
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"),
        exec_runner=Script(rev=revs, aft=afts),
    )
    first = asyncio.run(engine.run(only_task="T-1"))
    with pytest.raises(Died):
        asyncio.run(engine.run(only_task="T-1", run_id=first.run_id))

    outcome = asyncio.run(engine.run(only_task="T-1", run_id=first.run_id))

    assert outcome.ok, outcome.error
    journal = _journal(tmp_path)
    assert _ends(journal) == [("build/rev", 1)]  # the first pass's
    assert outcome.state.open_findings == 0
    assert collect_from_journal(journal, severities=None, nodes=None) == []
    assert build_report(journal)["tasks"][0]["open_findings"] == 0
