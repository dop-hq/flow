"""Tests for `dop findings` (collect, list, mark, view) and `findings_store` / `findings_view`."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

import dopflow.cli as cli_mod
import dopflow.findings_store as store
from dopflow import findings_view, terminal
from dopflow.cli import app
from dopflow.findings_store import (
    CollectedFinding,
    collect_into_file,
    findings_path,
    load_findings,
    make_dedup_key,
    merge_collected,
    update_triage_atomic,
)
from dopflow.findings_view import (
    filter_records,
    format_location,
    format_status,
    format_verdict,
    render_table,
)
from dopflow.journal import (
    EventJournal,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    RunStartedEvent,
    UnitRunStartedEvent,
)
from dopflow.plain_console import PlainTextConsole

runner = CliRunner()


def _write_events(runs_dir: Path, run_id: str, events: list[Any]) -> EventJournal:
    journal = EventJournal(runs_dir / run_id)
    for ev in events:
        journal.append(ev)
    return journal


def test_help_flags_work_on_findings_group_and_every_subcommand() -> None:
    for args in (
        ["findings", "--help"],
        ["findings", "-h"],
        ["findings", "collect", "--help"],
        ["findings", "collect", "-h"],
        ["findings", "list", "--help"],
        ["findings", "list", "-h"],
        ["findings", "mark", "--help"],
        ["findings", "mark", "-h"],
        ["findings", "view", "--help"],
        ["findings", "view", "-h"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"
        assert "Usage:" in res.output


def test_collect_loop_ended_and_idempotency_across_three_runs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    finding = {
        "id": "F1",
        "file": "./src\\app.py",
        "line": 42,
        "severity": "low",
        "body": "Minor   naming   issue",
        "actionable": False,
    }
    for run_id, ts in (
        ("20261218-1000-aaaa", "2026-12-18T10:00:05Z"),
        ("20261218-1100-bbbb", "2026-12-18T11:00:05Z"),
        ("20261218-1200-cccc", "2026-12-18T12:00:05Z"),
    ):
        _write_events(
            runs,
            run_id,
            [
                RunStartedEvent(ts=ts, run_id=run_id, workflow="wf", entry="unit", only_task="TASK-1"),
                NodeStartedEvent(
                    ts=ts,
                    node_id="unit/implement",
                    flow="unit",
                    step_id="implement",
                    node_type="agent",
                    task_id="TASK-1",
                    log_path=f"/logs/{run_id}/implement.jsonl",
                ),
                NodeCompletedEvent(
                    ts=ts,
                    node_id="unit/implement",
                    task_id="TASK-1",
                    outputs={
                        "implement.verdicts": [
                            {"id": "F1", "verdict": "rejected", "reason": "out of scope"}
                        ]
                    },
                ),
                LoopEndedEvent(
                    ts=ts,
                    node_id="unit/review",
                    task_id="TASK-1",
                    flow="unit",
                    step_id="review",
                    attempt=2,
                    reason="no_blocking",
                    outcome="pass",
                    open_findings=[finding],
                    residual="note",
                ),
            ],
        )

    first = collect_into_file(runs, out, severities={"low"})
    assert (first.added, first.merged, first.total, first.runs_scanned) == (1, 2, 1, 3)

    records = load_findings(out)
    assert len(records) == 1
    rec = records[0]
    assert rec.file == "src/app.py"
    assert rec.line == 42
    assert rec.actionable is False
    assert rec.source.run_id == "20261218-1000-aaaa"
    assert rec.last_seen.run_id == "20261218-1200-cccc"
    assert rec.last_seen.count == 3
    assert len(rec.occurrences) == 3
    assert rec.verdict is not None
    assert rec.verdict.status == "rejected"
    assert rec.verdict.reason == "out of scope"
    assert rec.verdict.node == "implement"
    assert rec.verdict.log_path == "/logs/20261218-1000-aaaa/implement.jsonl"

    # Mark triage and re-run collect: intermediate run must NOT increment count or alter triage.
    update_triage_atomic(out, rec.id, status="skipped", reason="later")
    second = collect_into_file(runs, out, severities={"low"})
    assert (second.added, second.merged, second.existing, second.total) == (0, 0, 1, 1)

    after = load_findings(out)[0]
    assert after.last_seen.count == 3
    assert after.triage.status == "skipped"
    assert after.triage.reason == "later"


def test_fixed_verdict_before_loop_ended_does_not_suppress_reopened_finding(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    run_id = "20261218-1300-dddd"
    _write_events(
        runs,
        run_id,
        [
            RunStartedEvent(ts="2026-12-18T13:00:00Z", run_id=run_id, workflow="wf", entry="unit", only_task="TASK-2"),
            NodeStartedEvent(
                ts="2026-12-18T13:01:00Z",
                node_id="unit/implement",
                flow="unit",
                step_id="implement",
                node_type="agent",
                task_id="TASK-2",
                log_path="/logs/implement-1.jsonl",
            ),
            NodeCompletedEvent(
                ts="2026-12-18T13:02:00Z",
                node_id="unit/implement",
                task_id="TASK-2",
                outputs={"implement.verdicts": [{"id": "F1", "verdict": "fixed"}]},
            ),
            LoopEndedEvent(
                ts="2026-12-18T13:03:00Z",
                node_id="unit/review",
                task_id="TASK-2",
                flow="unit",
                step_id="review",
                attempt=2,
                reason="no_blocking",
                outcome="pass",
                open_findings=[
                    {"id": "F1", "file": "a.py", "line": 10, "severity": "low", "body": "Still open"}
                ],
            ),
        ],
    )

    res = collect_into_file(runs, out, severities={"low"})
    assert res.added == 1
    rec = load_findings(out)[0]
    assert rec.body == "Still open"
    assert rec.verdict is not None and rec.verdict.status == "fixed"


def test_fallback_findings_exclude_later_fixed_verdict_and_recover_aborted_runs(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    run_id = "20261218-1400-eeee"
    journal = _write_events(
        runs,
        run_id,
        [
            RunStartedEvent(ts="2026-12-18T14:00:00Z", run_id=run_id, workflow="wf", entry="wave"),
            NodeFailedEvent(
                ts="2026-12-18T14:01:00Z",
                node_id="wave/wave-review",
                task_id=None,
                error="interrupted",
                outputs={
                    "wave-review.findings": [
                        {"id": "F1", "file": "x.py", "line": 5, "severity": "low", "body": "Fixed one"},
                        {"id": "F2", "file": "y.py", "line": 9, "severity": "low", "body": "Open one"},
                    ]
                },
            ),
            NodeCompletedEvent(
                ts="2026-12-18T14:02:00Z",
                node_id="wave/repair",
                task_id=None,
                outputs={"repair.verdicts": [{"id": "F1", "verdict": "fixed"}]},
            ),
        ],
    )
    # Append a torn trailing JSON line (simulated SIGKILL mid-write).
    with journal.events_path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "node_started", "truncated')

    res = collect_into_file(runs, out, severities={"low"})
    assert res.added == 1
    records = load_findings(out)
    assert [r.body for r in records] == ["Open one"]


def test_resumed_run_clears_stale_loop_ended_findings(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    run_id = "20261218-1500-ffff"
    _write_events(
        runs,
        run_id,
        [
            RunStartedEvent(ts="2026-12-18T15:00:00Z", run_id=run_id, workflow="wf", entry="unit", only_task="TASK-3"),
            LoopEndedEvent(
                ts="2026-12-18T15:01:00Z",
                node_id="unit/review",
                task_id="TASK-3",
                flow="unit",
                step_id="review",
                attempt=2,
                reason="max",
                outcome="fail",
                open_findings=[
                    {"id": "F1", "file": "old.py", "line": 1, "severity": "low", "body": "Stale finding"}
                ],
            ),
            NodeStartedEvent(
                ts="2026-12-18T15:05:00Z",
                node_id="unit/review",
                flow="unit",
                step_id="review",
                node_type="agent",
                task_id="TASK-3",
                attempt=3,
            ),
            NodeCompletedEvent(
                ts="2026-12-18T15:06:00Z",
                node_id="unit/review",
                task_id="TASK-3",
                outputs={"review.findings": []},
            ),
        ],
    )

    res = collect_into_file(runs, out, severities={"low"})
    assert res.added == 0
    assert load_findings(out) == []


def test_wave_run_expands_unit_runs_and_since_accepts_run_id_or_timestamp(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    wave_id = "20261219-1000-a001"
    unit_id = "20261219-1001-b001"
    later_id = "20261219-1200-b002"

    _write_events(
        runs,
        wave_id,
        [
            RunStartedEvent(ts="2026-12-19T10:00:00Z", run_id=wave_id, workflow="wf", entry="wave"),
            UnitRunStartedEvent(
                ts="2026-12-19T10:01:00Z",
                node_id="wave/lanes",
                unit="TASK-10",
                lane="lane-TASK-10",
                run_id=unit_id,
            ),
        ],
    )
    _write_events(
        runs,
        unit_id,
        [
            RunStartedEvent(ts="2026-12-19T10:01:00Z", run_id=unit_id, workflow="wf", entry="unit", only_task="TASK-10"),
            LoopEndedEvent(
                ts="2026-12-19T10:02:00Z",
                node_id="unit/plan-review",
                task_id="TASK-10",
                flow="unit",
                step_id="plan-review",
                attempt=1,
                reason="no_blocking",
                outcome="pass",
                open_findings=[{"id": "F1", "file": "p.md", "line": 3, "severity": "low", "body": "Plan nit"}],
            ),
        ],
    )
    _write_events(
        runs,
        later_id,
        [
            RunStartedEvent(ts="2026-12-19T12:00:00Z", run_id=later_id, workflow="wf", entry="unit", only_task="TASK-11"),
            LoopEndedEvent(
                ts="2026-12-19T12:02:00Z",
                node_id="unit/review",
                task_id="TASK-11",
                flow="unit",
                step_id="review",
                attempt=1,
                reason="no_blocking",
                outcome="pass",
                open_findings=[{"id": "F1", "file": "c.py", "line": 8, "severity": "medium", "body": "Code issue"}],
            ),
        ],
    )

    wave_res = collect_into_file(runs, out, run_ids=[wave_id], severities={"low"})
    assert wave_res.runs_scanned == 2
    assert [r.body for r in load_findings(out)] == ["Plan nit"]

    out_ts = tmp_path / "since_ts.jsonl"
    ts_res = collect_into_file(runs, out_ts, since="2026-12-19T11:00:00Z", severities=None)
    assert ts_res.runs_scanned == 1
    assert [r.body for r in load_findings(out_ts)] == ["Code issue"]

    out_id = tmp_path / "since_id.jsonl"
    id_res = collect_into_file(runs, out_id, since=later_id, severities=None)
    assert id_res.runs_scanned == 1
    assert [r.body for r in load_findings(out_id)] == ["Code issue"]


def test_update_triage_atomic_reloads_and_preserves_concurrent_collect(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    _write_events(
        runs,
        "20261219-1300-a001",
        [
            RunStartedEvent(ts="2026-12-19T13:00:00Z", run_id="20261219-1300-a001", workflow="wf", entry="unit"),
            LoopEndedEvent(
                ts="2026-12-19T13:01:00Z",
                node_id="unit/review",
                task_id="TASK-1",
                flow="unit",
                step_id="review",
                attempt=1,
                reason="no_blocking",
                outcome="pass",
                open_findings=[{"id": "F1", "file": "a.py", "line": 1, "severity": "low", "body": "First"}],
            ),
        ],
    )
    collect_into_file(runs, out, severities={"low"})
    first_id = load_findings(out)[0].id

    # Simulate a concurrent collect adding a second finding while a viewer already held the first.
    _write_events(
        runs,
        "20261219-1305-a002",
        [
            RunStartedEvent(ts="2026-12-19T13:05:00Z", run_id="20261219-1305-a002", workflow="wf", entry="unit"),
            LoopEndedEvent(
                ts="2026-12-19T13:06:00Z",
                node_id="unit/review",
                task_id="TASK-2",
                flow="unit",
                step_id="review",
                attempt=1,
                reason="no_blocking",
                outcome="pass",
                open_findings=[{"id": "F1", "file": "b.py", "line": 2, "severity": "low", "body": "Second"}],
            ),
        ],
    )
    collect_into_file(runs, out, severities={"low"})

    all_after, updated = update_triage_atomic(out, first_id, status="task", task="TASK-99")
    assert len(all_after) == 2
    assert updated.triage.status == "task"
    assert updated.triage.task == "TASK-99"
    assert {r.body for r in load_findings(out)} == {"First", "Second"}


def _during_scan(monkeypatch: pytest.MonkeyPatch, action: Callable[[], object]) -> None:
    """Run `action` once, right after `collect` first reads a run journal."""
    real = store._read_run_findings
    pending = [action]

    def read(journal: EventJournal) -> Any:
        run = real(journal)
        if pending:
            pending.pop()()
        return run

    monkeypatch.setattr(store, "_read_run_findings", read)


@pytest.mark.parametrize("change", ["updated", "merged", "added"])
def test_triage_saved_while_collect_scans_survives_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    runs, out, journal = _open_run(tmp_path)
    if change == "updated":
        journal.append(_verdict("2026-12-24T10:02:00Z", "rejected", "by design"))
    else:
        finding = _NIT if change == "merged" else {**_NIT, "line": 2, "body": "Other"}
        _write_events(runs, "20261224-1100-b002", [_review_round("2026-12-24T11:01:00Z", finding)])
    first_id = load_findings(out)[0].id
    _during_scan(monkeypatch, lambda: update_triage_atomic(out, first_id, status="task", task="T-9"))

    res = collect_into_file(runs, out)

    assert getattr(res, change) == 1
    records = load_findings(out)
    assert (records[0].triage.status, records[0].triage.task) == ("task", "T-9")
    assert len(records) == (2 if change == "added" else 1)
    assert (records[0].verdict is not None) == (change == "updated")
    assert records[0].last_seen.count == (2 if change == "merged" else 1)
    assert list(tmp_path.glob("*findings*")) == [out]  # no lock or temp file stays behind


def test_collect_scans_again_when_another_collect_writes_during_its_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(_verdict("2026-12-24T10:02:00Z", "rejected", "by design"))

    def finish_the_run_and_collect() -> None:
        journal.append(_clean_end("2026-12-24T10:03:00Z"))
        _write_events(
            runs, "20261224-1100-b002", [_review_round("2026-12-24T11:01:00Z", {**_NIT, "body": "Other"})]
        )
        collect_into_file(runs, out)

    _during_scan(monkeypatch, finish_the_run_and_collect)

    collect_into_file(runs, out)

    assert [(r.body, r.resolved) for r in load_findings(out)] == [("Nit", True), ("Other", False)]


@pytest.mark.parametrize("first", ["collect", "mark"])
def test_collect_and_triage_writes_take_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(_verdict("2026-12-24T10:02:00Z", "rejected", "by design"))
    first_id = load_findings(out)[0].id
    writers: dict[str, Callable[[], object]] = {
        "collect": lambda: collect_into_file(runs, out),
        "mark": lambda: update_triage_atomic(out, first_id, status="skipped"),
    }
    second = "mark" if first == "collect" else "collect"
    real_write = store.write_findings_atomic
    writing, release = threading.Event(), threading.Event()

    def write(path: Path, records: Any) -> None:
        if threading.current_thread().name == first:
            writing.set()
            assert release.wait(10)
        real_write(path, records)

    monkeypatch.setattr(store, "write_findings_atomic", write)
    holder = threading.Thread(target=writers[first], name=first, daemon=True)
    waiter = threading.Thread(target=writers[second], name=second, daemon=True)
    holder.start()
    assert writing.wait(10)
    waiter.start()
    waiter.join(0.5)
    blocked = waiter.is_alive()
    release.set()
    holder.join(10)
    waiter.join(10)

    assert blocked, f"{second} did not wait for {first}"
    rec = load_findings(out)[0]
    assert rec.triage.status == "skipped"
    assert rec.verdict is not None and rec.verdict.status == "rejected"


def test_cli_collect_list_mark_and_view_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "triage.jsonl"
    _write_events(
        runs,
        "20261219-1400-c001",
        [
            RunStartedEvent(ts="2026-12-19T14:00:00Z", run_id="20261219-1400-c001", workflow="wf", entry="unit"),
            LoopEndedEvent(
                ts="2026-12-19T14:01:00Z",
                node_id="unit/test-review",
                task_id="TASK-20",
                flow="unit",
                step_id="test-review",
                attempt=1,
                reason="no_blocking",
                outcome="pass",
                open_findings=[
                    {"id": "F1", "file": "tests/a.py", "line": 12, "severity": "low", "body": "Assert message"},
                    {"id": "F2", "file": "tests/b.py", "line": 20, "severity": "medium", "body": "Missing branch"},
                ],
            ),
        ],
    )

    # Dry-run writes nothing.
    dry = runner.invoke(
        app,
        ["findings", "collect", "--runs-dir", str(runs), "-o", str(out), "--severity", "all", "--dry-run", "--json"],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output)["added"] == 2
    assert not out.exists()

    # Real collect writes file.
    col = runner.invoke(
        app,
        ["findings", "collect", "--runs-dir", str(runs), "-o", str(out), "--severity", "all", "--node", "test-review", "--json"],
    )
    assert col.exit_code == 0, col.output
    summary = json.loads(col.output)
    assert (summary["added"], summary["total"]) == (2, 2)

    # List JSON with search.
    listed = runner.invoke(app, ["findings", "list", str(out), "--search", "branch", "--json"])
    assert listed.exit_code == 0, listed.output
    items = json.loads(listed.output)
    assert len(items) == 1
    fid = items[0]["id"]

    # Mark without --task when --status task fails with exit 2.
    bad_mark = runner.invoke(app, ["findings", "mark", fid, "--status", "task", "-f", str(out)])
    assert bad_mark.exit_code == 2

    # Mark as rejected, then verify open filter hides it while rejected filter shows it.
    marked = runner.invoke(
        app,
        ["findings", "mark", fid, "--status", "rejected", "--reason", "not needed", "-f", str(out), "--json"],
    )
    assert marked.exit_code == 0, marked.output
    assert json.loads(marked.output)["triage"]["status"] == "rejected"

    open_list = runner.invoke(app, ["findings", "list", str(out), "--filter", "open", "--json"])
    assert len(json.loads(open_list.output)) == 1
    rej_list = runner.invoke(app, ["findings", "list", str(out), "--filter", "rejected", "--json"])
    assert len(json.loads(rej_list.output)) == 1

    # View --dump renders static table and honors --filter and --search.
    dumped = runner.invoke(
        app,
        ["findings", "view", str(out), "--dump", "--filter", "all", "--search", "Assert"],
        env={"COLUMNS": "160"},
    )
    assert dumped.exit_code == 0, dumped.output
    assert "Assert message" in dumped.output
    assert "Missing branch" not in dumped.output

    # When interactive TTY, view forwards both --filter and --search to run_view_tui.
    captured: dict[str, Any] = {}

    def fake_tui(path: Path, records: list[CollectedFinding], *, initial_filter: str, initial_search: str) -> None:
        captured.update(path=path, count=len(records), initial_filter=initial_filter, initial_search=initial_search)

    monkeypatch.setattr(findings_view, "run_view_tui", fake_tui)
    monkeypatch.setattr(findings_view, "curses_available", lambda: True)
    monkeypatch.setattr(terminal, "attached_terminal", lambda: True)
    res_tui = runner.invoke(app, ["findings", "view", str(out), "--filter", "rejected", "--search", "branch"])
    assert res_tui.exit_code == 0, res_tui.output
    assert captured == {"path": out, "count": 2, "initial_filter": "rejected", "initial_search": "branch"}


def test_findings_path_precedence_and_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pol = tmp_path / "policy.yaml"
    pol.write_text("paths:\n  findings: '{repo}/custom/findings.jsonl'\n", encoding="utf-8")
    monkeypatch.delenv("DOP_FINDINGS", raising=False)
    assert findings_path(None, repo=tmp_path, policy_path=pol) == tmp_path.resolve() / "custom" / "findings.jsonl"
    monkeypatch.setenv("DOP_FINDINGS", str(tmp_path / "env.jsonl"))
    assert findings_path(None, repo=tmp_path, policy_path=pol) == tmp_path / "env.jsonl"
    assert findings_path(tmp_path / "flag.jsonl", repo=tmp_path, policy_path=pol) == tmp_path / "flag.jsonl"

    assert make_dedup_key("./a\\b.py", 10, "Hello   World") == make_dedup_key("a/b.py", 10, "hello world")

    # Collision widening when two distinct dedup keys share an 8-char prefix.
    base = CollectedFinding.model_validate(
        {
            "id": "f_12345678",
            "dedup_key": "sha256:12345678aaaa0000",
            "severity": "low",
            "file": "a.py",
            "line": 1,
            "body": "A",
            "source": {"run_id": "r1", "node": "review", "found_at": "2026-12-19T00:00:00Z"},
            "last_seen": {"run_id": "r1", "found_at": "2026-12-19T00:00:00Z", "count": 1},
        }
    )
    colliding = base.model_copy(
        update={"dedup_key": "sha256:12345678bbbb0000", "body": "B"},
        deep=True,
    )
    merged, added, _ = merge_collected([base], [colliding])
    assert added == 1
    assert merged[0].id == "f_12345678"
    assert merged[1].id == "f_12345678bbbb"
    assert format_status(merged[0]) == "new"
    assert format_location(merged[0]) == "a.py:1"
    assert format_verdict(merged[0]) == "-"
    assert len(filter_records(merged, status_filter="open", severities={"low"}, nodes={"review"})) == 2


def _review_round(ts: str, *findings: dict[str, Any]) -> NodeCompletedEvent:
    return NodeCompletedEvent(
        ts=ts, node_id="unit/review", task_id="TASK-1", outputs={"review.findings": list(findings)}
    )


def _verdict(ts: str, verdict: str, reason: str | None = None) -> NodeCompletedEvent:
    entry = {"id": "F1", "verdict": verdict, "reason": reason}
    return NodeCompletedEvent(
        ts=ts, node_id="unit/implement", task_id="TASK-1", outputs={"implement.verdicts": [entry]}
    )


def _clean_end(ts: str) -> LoopEndedEvent:
    return LoopEndedEvent(
        ts=ts,
        node_id="unit/review",
        task_id="TASK-1",
        flow="unit",
        step_id="review",
        attempt=2,
        reason="no_blocking",
        outcome="pass",
        open_findings=[],
    )


_NIT = {"id": "F1", "file": "a.py", "line": 1, "severity": "low", "body": "Nit"}


def _open_run(tmp_path: Path) -> tuple[Path, Path, EventJournal]:
    """A run still in progress whose review delivered one finding, collected once."""
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"
    journal = _write_events(
        runs,
        "20261224-1000-a001",
        [
            RunStartedEvent(ts="2026-12-24T10:00:00Z", run_id="20261224-1000-a001", workflow="wf", entry="unit"),
            _review_round("2026-12-24T10:01:00Z", _NIT),
        ],
    )
    assert collect_into_file(runs, out).added == 1
    return runs, out, journal


@pytest.mark.parametrize("answered", [True, False])
def test_finding_collected_during_a_run_and_fixed_later_is_not_offered_as_new(
    tmp_path: Path, answered: bool
) -> None:
    runs, out, journal = _open_run(tmp_path)
    if answered:
        journal.append(_verdict("2026-12-24T10:02:00Z", "fixed"))
    journal.append(_review_round("2026-12-24T10:03:00Z"))
    journal.append(_clean_end("2026-12-24T10:03:01Z"))

    res = collect_into_file(runs, out)
    assert (res.added, res.merged, res.updated, res.total) == (0, 0, 1, 1)
    rec = load_findings(out)[0]
    assert rec.resolved is True
    assert rec.triage.status == "new" and rec.triage.updated_at is None
    assert (rec.verdict.status if rec.verdict else None) == ("fixed" if answered else None)
    for status in ("open", "new"):
        assert filter_records([rec], status_filter=status) == []
    assert filter_records([rec], status_filter="all") == [rec]
    assert format_status(rec) == "resolved"


def test_late_rejection_is_stored(tmp_path: Path) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(_verdict("2026-12-24T10:02:00Z", "rejected", "by design"))

    res = collect_into_file(runs, out)
    assert (res.added, res.merged, res.updated) == (0, 0, 1)
    rec = load_findings(out)[0]
    assert rec.verdict is not None
    assert (rec.verdict.status, rec.verdict.reason) == ("rejected", "by design")
    assert rec.resolved is False


@pytest.mark.parametrize("status", ["new", "skipped", "task", "rejected"])
def test_collect_keeps_the_triage_a_person_entered_on_a_resolved_finding(tmp_path: Path, status: Any) -> None:
    runs, out, journal = _open_run(tmp_path)
    _, marked = update_triage_atomic(out, load_findings(out)[0].id, status=status, task="TASK-9", reason="mine")
    journal.append(_clean_end("2026-12-24T10:03:00Z"))

    collect_into_file(runs, out)
    rec = load_findings(out)[0]
    assert rec.triage == marked.triage
    assert rec.resolved is True
    assert filter_records([rec], status_filter=status) == [rec]
    assert format_status(rec) == ("TASK-9" if status == "task" else status)


def test_resolved_finding_that_a_review_delivers_again_is_offered_again(tmp_path: Path) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(_verdict("2026-12-24T10:02:00Z", "fixed"))
    collect_into_file(runs, out)
    assert load_findings(out)[0].resolved is True

    journal.append(_review_round("2026-12-24T10:03:00Z", _NIT))
    collect_into_file(runs, out)
    assert load_findings(out)[0].resolved is False


def test_finding_another_run_leaves_open_or_cannot_show_stays_unresolved(tmp_path: Path) -> None:
    runs, out, journal = _open_run(tmp_path)
    other = _write_events(
        runs,
        "20261224-1100-b002",
        [
            RunStartedEvent(ts="2026-12-24T11:00:00Z", run_id="20261224-1100-b002", workflow="wf", entry="unit"),
            _review_round("2026-12-24T11:01:00Z", _NIT),
        ],
    )
    collect_into_file(runs, out)
    journal.append(_clean_end("2026-12-24T10:03:00Z"))

    collect_into_file(runs, out, run_ids=[journal.run_id])
    assert load_findings(out)[0].resolved is False

    other.events_path.unlink()
    collect_into_file(runs, out)
    assert load_findings(out)[0].resolved is False


def test_collect_that_changes_nothing_does_not_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(_verdict("2026-12-24T10:02:00Z", "rejected", "by design"))
    collect_into_file(runs, out)

    def refuse(*args: Any) -> None:
        raise AssertionError("wrote the findings file")

    monkeypatch.setattr("dopflow.findings_store.write_findings_atomic", refuse)
    res = collect_into_file(runs, out)
    assert (res.added, res.merged, res.updated) == (0, 0, 0)


def _literal_finding(**overrides: Any) -> CollectedFinding:
    fields: dict[str, Any] = {
        "id": "f_1",
        "dedup_key": "k1",
        "file": "app/[id]/page.tsx",
        "body": "fix [/login] route",
        "severity": "low",
        "source": {"run_id": "r", "node": "unit/review", "found_at": "2026-12-25T00:00:00Z"},
        "last_seen": {"run_id": "r", "found_at": "2026-12-25T00:00:00Z"},
    }
    return CollectedFinding.model_validate({**fields, **overrides})


@pytest.mark.parametrize("command", [["list"], ["view", "--dump"]])
def test_cli_tables_print_external_text_literally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.setattr(cli_mod, "console", PlainTextConsole(width=400, color_system=None))
    path = tmp_path / "findings.jsonl"
    path.write_text(_literal_finding().model_dump_json() + "\n", encoding="utf-8")
    res = runner.invoke(app, ["findings", command[0], str(path), *command[1:]])
    assert res.exit_code == 0, res.output
    for text in ("fix [/login] route", "app/[id]/page.tsx", "[filter=open]"):
        assert text in res.output


@pytest.mark.parametrize("own_console", [True, False])
def test_render_table_prints_every_external_cell_verbatim(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, own_console: bool
) -> None:
    def text(name: str) -> str:
        return rf"{name}\[x] [/y] :100:"

    rec = _literal_finding(
        file=text("file"),
        body=text("body"),
        severity=text("sev"),
        source={"run_id": "r", "node": text("node"), "task": text("source"), "found_at": "now"},
        verdict={"status": text("verdict"), "node": "n"},
        triage={"status": "task", "task": text("linked")},
    )
    monkeypatch.setenv("COLUMNS", "400")
    render_table([rec], status_filter="all", console=None if own_console else Console(width=400))
    out = capsys.readouterr().out
    for name in ("file", "body", "sev", "node", "source", "verdict", "linked"):
        assert text(name) in out, name
    assert "[filter=all]" in out


def test_finding_in_loop_end_stays_despite_a_later_fixed_verdict(tmp_path: Path) -> None:
    runs, out, journal = _open_run(tmp_path)
    journal.append(
        _clean_end("2026-12-24T10:02:00Z").model_copy(update={"open_findings": [_NIT]})
    )
    journal.append(_verdict("2026-12-24T10:03:00Z", "fixed"))

    collect_into_file(runs, out)
    assert load_findings(out)[0].resolved is False


def test_fixed_verdict_of_one_task_leaves_the_same_finding_id_of_another_open(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    out = tmp_path / "findings.jsonl"

    def review(task: str, body: str) -> NodeCompletedEvent:
        finding = {**_NIT, "body": body}
        return NodeCompletedEvent(node_id="unit/review", task_id=task, outputs={"review.findings": [finding]})

    _write_events(
        runs,
        "20261224-1000-a001",
        [
            RunStartedEvent(run_id="20261224-1000-a001", workflow="wf", entry="unit"),
            review("TASK-1", "Nit of task one"),
            review("TASK-2", "Nit of task two"),
            NodeCompletedEvent(
                node_id="unit/implement",
                task_id="TASK-1",
                outputs={"implement.verdicts": [{"id": "F1", "verdict": "fixed"}]},
            ),
        ],
    )

    collect_into_file(runs, out)
    assert [(r.body, r.verdict, r.resolved) for r in load_findings(out)] == [("Nit of task two", None, False)]
