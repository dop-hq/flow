"""A resumed or closed run is reported by its latest segment."""

from pathlib import Path

from dopflow.journal import (
    EventJournal,
    JournalEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    TaskPark,
    reconstruct_state,
    run_segments_ms,
    run_wall_clock_ms,
)
from dopflow.report import build_report

MINUTE_MS = 60_000


def _start(ts: str, *, resumed: bool = False) -> RunStartedEvent:
    return RunStartedEvent(ts=ts, run_id="r", workflow="w", entry="build", resumed=resumed)


def _node(ts: str) -> NodeStartedEvent:
    return NodeStartedEvent(ts=ts, node_id="build/gate", flow="build", step_id="gate", node_type="exec")


def _interrupted() -> list[JournalEvent]:
    return [_start("2026-12-09T10:00:00Z"), _node("2026-12-09T10:05:00Z")]


def _failed() -> list[JournalEvent]:
    return [
        *_interrupted(),
        RunCompletedEvent(
            ts="2026-12-09T10:10:00Z", run_id="r", ok=False, duration_ms=10 * MINUTE_MS,
            park=TaskPark(kind="question", reason="which one?"),
        ),
    ]


def test_a_run_closed_days_after_its_interruption_reports_the_time_it_worked(tmp_path: Path) -> None:
    events = [*_interrupted(), RunClosedEvent(ts="2026-12-12T10:00:00Z", run_id="r")]
    assert run_segments_ms(events) == [5 * MINUTE_MS]
    assert run_wall_clock_ms(events) == 5 * MINUTE_MS
    journal = EventJournal(tmp_path / "r")
    for ev in events:
        journal.append(ev)
    report = build_report(journal)
    assert report["duration_ms"] == report["wall_clock_ms"] == 5 * MINUTE_MS


def test_a_resumed_run_does_not_report_the_end_of_an_earlier_segment() -> None:
    running = [*_failed(), _start("2026-12-10T10:00:00Z", resumed=True)]
    for events in (running, [*running, _node("2026-12-10T10:02:00Z")]):
        state = reconstruct_state(events)
        assert state.status == "interrupted"
        assert state.finished_at is None
        assert state.park is None
        assert run_wall_clock_ms(events) == (24 * 60 + (events[-1] is not running[-1]) * 2) * MINUTE_MS


def test_a_completed_run_never_resumed_keeps_its_figures() -> None:
    # events journaled after the end, such as a board write made up later, do not stretch it
    events = [*_failed(), _node("2026-12-11T10:00:00Z")]
    state = reconstruct_state(events)
    assert state.finished_at == "2026-12-09T10:10:00Z"
    assert state.park is not None
    assert run_segments_ms(events) == [10 * MINUTE_MS]
    assert run_wall_clock_ms(events) == 10 * MINUTE_MS
    closed = [*events, RunClosedEvent(ts="2026-12-12T10:00:00Z", run_id="r")]
    assert run_segments_ms(closed) == [10 * MINUTE_MS]
    assert run_wall_clock_ms(closed) == 10 * MINUTE_MS


def test_a_completed_node_does_not_count_after_the_close() -> None:
    events = [
        *_interrupted(),
        RunClosedEvent(ts="2026-12-12T10:00:00Z", run_id="r"),
        NodeCompletedEvent(ts="2026-12-13T10:00:00Z", node_id="build/gate"),
    ]
    assert run_segments_ms(events) == [5 * MINUTE_MS]
    assert run_wall_clock_ms(events) == 5 * MINUTE_MS
