from pathlib import Path

import pytest

from dopflow.journal import (
    EventJournal,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RunCompletedEvent,
    RunStartedEvent,
    SessionBoundEvent,
    ToolDeniedEvent,
    find_latest_run,
    find_resumable_run,
    reconstruct_state,
)


def test_journal_roundtrip_and_sticky_resume(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    j = EventJournal(runs_dir / "20261208T200000Z-aaaa1111")
    j.append(RunStartedEvent(run_id=j.run_id, workflow="demo", entry="build", only_task="TASK-1"))
    j.append(
        NodeStartedEvent(
            node_id="build/prep",
            flow="build",
            step_id="prep",
            module="prep",
            node_type="exec",
            task_id="TASK-1",
        )
    )
    j.append(NodeCompletedEvent(node_id="build/prep", task_id="TASK-1", duration_ms=42, outputs={"x": 1}))
    j.append(
        NodeStartedEvent(
            node_id="build/impl",
            flow="build",
            step_id="impl",
            module="impl",
            node_type="agent",
            task_id="TASK-1",
            account="agy-gemini",
            harness="agy",
            model="gemini-4-neon-medium",
            experiment="exp1",
            arm="agy-solo",
            log_path="/tmp/impl.jsonl",
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="TASK-1", session_id="conv-99"))
    j.append(ToolDeniedEvent(node_id="build/impl", task_id="TASK-1", tool="run_command", reason="denied"))
    j.append(NodeWaitingEvent(node_id="build/impl", task_id="TASK-1", reason="quota", wait_seconds=30))

    # Simulate a torn final write on SIGKILL (no trailing newline)
    with j.events_path.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "node_comple')

    state = j.reconstruct()
    assert state.status == "interrupted"
    assert state.is_node_completed("build/prep", "TASK-1") is True
    assert state.is_node_interrupted("build/impl", "TASK-1") is True
    assert state.outputs == {"x": 1}
    assert state.total_denials == 1

    sticky, sid = state.resume_binding_for("build/impl", "TASK-1")
    assert sticky is not None
    assert sticky.harness == "agy"
    assert sticky.model == "gemini-4-neon-medium"
    assert sticky.arm == "agy-solo"
    assert sid == "conv-99"

    resumable = find_resumable_run(runs_dir, workflow="demo", only_task="TASK-1")
    assert resumable is not None and resumable.run_id == j.run_id
    assert find_latest_run(runs_dir) is not None


def test_journal_loop_invalidates_trailing_steps_and_completes(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "run-2")
    j.append(RunStartedEvent(run_id="run-2", workflow="wf", entry="task", only_task="T1"))
    j.append(
        NodeStartedEvent(
            node_id="task/impl", flow="task", step_id="impl", node_type="agent", task_id="T1", attempt=1
        )
    )
    j.append(NodeCompletedEvent(node_id="task/impl", task_id="T1", tokens=100))
    j.append(
        NodeStartedEvent(
            node_id="task/rev", flow="task", step_id="rev", node_type="agent", task_id="T1", attempt=1
        )
    )
    j.append(NodeCompletedEvent(node_id="task/rev", task_id="T1", tokens=50))
    # Loop jumps back to impl (attempt 2) and crashes before completing
    j.append(
        NodeStartedEvent(
            node_id="task/impl", flow="task", step_id="impl", node_type="agent", task_id="T1", attempt=2
        )
    )

    st = j.reconstruct()
    assert st.is_node_interrupted("task/impl", "T1") is True
    assert st.is_node_completed("task/rev", "T1") is False

    j.append(NodeFailedEvent(node_id="task/impl", task_id="T1", error="boom", end_kind="error"))
    j.append(RunCompletedEvent(run_id="run-2", ok=False, error="boom"))
    st2 = j.reconstruct()
    assert st2.status == "failed"
    assert st2.error == "boom"
    assert st2.total_tokens == 150


def _review(j: EventJournal, task: str, attempt: int, findings: list[str]) -> None:
    j.append(
        NodeStartedEvent(
            node_id="build/review",
            flow="build",
            step_id="review",
            module="review",
            node_type="exec",
            task_id=task,
            attempt=attempt,
        )
    )
    j.append(NodeCompletedEvent(node_id="build/review", task_id=task, outputs={"review.findings": findings}))


def test_history_lists_attempts_in_order_and_is_scoped_to_the_task(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "runs" / "20261208T200000Z-bbbb2222")
    _review(j, "TASK-1", 1, ["a"])
    _review(j, "TASK-2", 1, ["other"])
    _review(j, "TASK-1", 2, ["b"])
    expected = [
        {"attempt": 1, "node": "build/review", "value": ["a"]},
        {"attempt": 2, "node": "build/review", "value": ["b"]},
    ]
    assert j.history("TASK-1") == {"review": {"findings": expected}}
    assert j.history("TASK-2") == {"review": {"findings": [{"attempt": 1, "node": "build/review", "value": ["other"]}]}}
    # a fresh reader of the same journal (as after `dop resume`) sees the same attempts
    assert EventJournal(j.run_dir).history("TASK-1") == {"review": {"findings": expected}}


def test_history_keeps_outputs_of_failed_attempts_and_names_the_node(tmp_path: Path) -> None:
    j = EventJournal(tmp_path / "runs" / "20261208T200000Z-cccc3333")
    j.append(
        NodeStartedEvent(
            node_id="build/review", flow="build", step_id="review", module="review",
            node_type="agent", task_id="TASK-1",
        )
    )
    j.append(
        NodeFailedEvent(
            node_id="build/review", task_id="TASK-1", error="findings", outputs={"review.findings": ["x"]}
        )
    )
    j.append(NodeStartedEvent(node_id="other/review", flow="other", step_id="review", module="review",
                              node_type="agent", task_id="TASK-1"))
    j.append(NodeCompletedEvent(node_id="other/review", task_id="TASK-1", outputs={"review.findings": []}))
    assert j.history("TASK-1")["review"]["findings"] == [
        {"attempt": 1, "node": "build/review", "value": ["x"]},
        {"attempt": 1, "node": "other/review", "value": []},
    ]
    # events appended after a read are picked up incrementally
    j.append(NodeCompletedEvent(node_id="other/review", task_id="TASK-1", outputs={"review.findings": ["y"]}))
    assert len(j.history("TASK-1")["review"]["findings"]) == 3


def test_journal_usage_persisted_aggregated_and_backward_compatible(tmp_path: Path) -> None:
    import json

    from dopflow.journal import session_usage
    from dopflow.protocols import TokenUsage

    # 1. Journal with usage across waiting, failed, and completed events
    j = EventJournal(tmp_path / "runs" / "run-usage")
    j.append(RunStartedEvent(run_id="run-usage", workflow="wf", entry="build", only_task="T1"))
    j.append(
        NodeStartedEvent(
            node_id="build/impl", flow="build", step_id="impl", node_type="agent", task_id="T1", attempt=1
        )
    )
    j.append(SessionBoundEvent(node_id="build/impl", task_id="T1", session_id="s1"))
    j.append(
        NodeWaitingEvent(
            node_id="build/impl",
            task_id="T1",
            reason="limit",
            tokens=100,
            usage=TokenUsage(input=10, output=5, cache_read=60, cache_write=25),
        )
    )
    j.append(
        NodeCompletedEvent(
            node_id="build/impl",
            task_id="T1",
            tokens=200,
            usage=TokenUsage(input=20, output=15, thinking=5, cache_read=140, cache_write=25),
        )
    )
    j.append(
        NodeStartedEvent(
            node_id="build/rev", flow="build", step_id="rev", node_type="agent", task_id="T1", attempt=1
        )
    )
    j.append(
        NodeFailedEvent(
            node_id="build/rev",
            task_id="T1",
            error="findings",
            tokens=50,
            usage=TokenUsage(input=5, output=5, cache_read=40),
        )
    )

    state = j.reconstruct()
    assert state.has_usage is True
    assert state.total_usage == TokenUsage(input=35, output=25, thinking=5, cache_read=240, cache_write=50)
    assert session_usage(j.read_events(), "s1") == TokenUsage(
        input=30, output=20, thinking=5, cache_read=200, cache_write=50
    )
    assert session_usage(j.read_events(), "unknown") is None

    # 2. Backward compatibility: legacy journal without usage field
    legacy = EventJournal(tmp_path / "runs" / "run-legacy")
    legacy.events_path.parent.mkdir(parents=True, exist_ok=True)
    legacy.events_path.write_text(
        "\n".join(
            [
                json.dumps({"event": "run_started", "run_id": "run-legacy", "workflow": "wf", "entry": "build"}),
                json.dumps({"event": "node_completed", "node_id": "build/impl", "task_id": "T1", "tokens": 500}),
                json.dumps(
                    {"event": "node_failed", "node_id": "build/rev", "task_id": "T1", "error": "x", "tokens": 100}
                ),
                json.dumps({"event": "node_waiting", "node_id": "build/rev", "task_id": "T1", "reason": "wait"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    legacy_state = legacy.reconstruct()
    assert legacy_state.has_usage is False
    assert legacy_state.total_usage == TokenUsage()
    assert legacy_state.total_tokens == 600


def _start(attempt: int, harness: str | None) -> NodeStartedEvent:
    return NodeStartedEvent(
        node_id="build/impl",
        flow="build",
        step_id="impl",
        module="impl",
        node_type="agent",
        task_id="TASK-1",
        attempt=attempt,
        harness=harness,
        model="m" if harness else None,
    )


@pytest.mark.parametrize(
    ("attempt", "harness"),
    [
        pytest.param(2, None, id="a-new-attempt-drops-the-route"),
        # an attempt number that runs again once it ended: its start alone replaces the route
        pytest.param(1, "agy", id="a-start-after-the-end-replaces-the-route"),
    ],
)
def test_a_start_after_an_ended_attempt_keeps_no_route_of_it(attempt: int, harness: str | None) -> None:
    ended = NodeFailedEvent(node_id="build/impl", task_id="TASK-1", attempt=1, error="boom")

    state = reconstruct_state([_start(1, "claude"), ended, _start(attempt, harness)])

    record = state.record("build/impl", "TASK-1")
    assert record is not None and record.harness == harness
    sticky = state.sticky_route_for("build/impl", "TASK-1")
    assert (sticky.harness if sticky else None) == harness
