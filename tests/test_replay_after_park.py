"""What a resume reads from a journal whose run parked on a step, or whose node changed sessions:
`build_replay_log` and `reconstruct_state` on journals built from the event classes."""

from typing import Literal

import pytest

from dopflow.journal import (
    EdgeTakenEvent,
    JournalEvent,
    LoopEndedEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    SessionBoundEvent,
    SwitchTakenEvent,
    WhenEvaluatedEvent,
    build_replay_log,
    node_key,
    reconstruct_state,
    when_key,
)

NODE = "build/impl"
KEY = node_key(NODE, "T-1")


def _started(
    node_id: str = NODE,
    task_id: str = "T-1",
    *,
    harness: str = "claude",
    switch_mode: Literal["continue", "park", "takeover", "restart"] | None = None,
) -> NodeStartedEvent:
    flow, step = node_id.split("/")
    return NodeStartedEvent(
        node_id=node_id,
        task_id=task_id,
        flow=flow,
        step_id=step,
        node_type="agent",
        harness=harness,
        model="m",
        switch_mode=switch_mode,
    )


def _completed(node_id: str = NODE, task_id: str = "T-1", **outputs: object) -> NodeCompletedEvent:
    return NodeCompletedEvent(node_id=node_id, task_id=task_id, outputs=outputs)


def _parked() -> list[JournalEvent]:
    return [
        NodeFailedEvent(node_id=NODE, task_id="T-1", error="gate failed"),
        NodeWaitingEvent(node_id=NODE, task_id="T-1", reason="parked", parks_step=True),
    ]


def _holds(task_id: str = "T-1") -> WhenEvaluatedEvent:
    return WhenEvaluatedEvent(
        node_id="build/check", task_id=task_id, flow="build", step_id="check", when="x", holds=True
    )


def test_a_park_passes_by_only_the_executions_and_decisions_of_its_task() -> None:
    other = _holds("T-2")
    replay = build_replay_log(
        [
            _started(),
            _started("build/check"),
            _completed("build/check"),
            _started(task_id="T-2"),
            other,
            _completed(task_id="T-2"),
            *_parked(),
        ]
    )
    passed_by = {key: [rec.superseded for rec in execs] for key, execs in replay.executions.items()}
    assert passed_by == {KEY: [True], node_key("build/check", "T-1"): [True], node_key(NODE, "T-2"): [False]}
    assert replay.whens == {when_key("build/check", "T-2", None): [other]}


def test_a_park_passes_by_from_the_last_execution_of_the_parked_step() -> None:
    holds = _holds()
    replay = build_replay_log(
        [
            _started(),
            _completed(),
            _started("build/check"),
            holds,
            _completed("build/check"),
            _started(),
            *_parked(),
        ]
    )
    assert [rec.superseded for rec in replay.executions[KEY]] == [False, True]
    assert [rec.superseded for rec in replay.executions[node_key("build/check", "T-1")]] == [False]
    assert replay.whens == {when_key("build/check", "T-1", None): [holds]}


def _switched(value: str, step_id: str = "pick", task_id: str = "T-1") -> SwitchTakenEvent:
    return SwitchTakenEvent(
        node_id=f"build/{step_id}",
        task_id=task_id,
        flow="build",
        step_id=step_id,
        by="kind",
        value=value,
        target=f"flow-{value}",
    )


def test_a_park_passes_by_only_the_switches_its_task_took_after_the_parked_step_started() -> None:
    before, other = _switched("a", "outer"), _switched("a", task_id="T-2")
    replay = build_replay_log(
        [before, _started(), _started(task_id="T-2"), _switched("a"), other, _completed(task_id="T-2"), *_parked()]
    )
    assert replay.switches == {node_key("build/outer", "T-1"): [before], node_key("build/pick", "T-2"): [other]}


@pytest.mark.parametrize("switch_mode", ["takeover", "restart"])
def test_a_replayed_takeover_or_restart_drops_the_session(switch_mode: Literal["takeover", "restart"]) -> None:
    replay = build_replay_log(
        [
            _started(),
            SessionBoundEvent(node_id=NODE, task_id="T-1", session_id="s-1"),
            _completed(),
            _started(switch_mode="continue"),
            SessionBoundEvent(node_id=NODE, task_id="T-1", session_id="s-1"),
            _started(harness="agy", switch_mode=switch_mode),
        ]
    )
    execution = replay.executions[KEY][-1]
    assert execution.session_id is None
    assert execution.new_session
    assert execution.route is not None and execution.route.harness == "agy"


def test_a_takeover_drops_the_old_session_id_from_the_state() -> None:
    state = reconstruct_state(
        [
            _started(),
            SessionBoundEvent(node_id=NODE, task_id="T-1", session_id="s-1"),
            _started(harness="agy", switch_mode="takeover"),
        ]
    )
    assert state.session_id_for(NODE, "T-1") is None
    assert state.nodes[KEY].session_id is None


def test_residual_findings_do_not_outlive_a_new_review() -> None:
    finding = {"id": "F1", "severity": "low", "title": "naming"}
    first_review: list[JournalEvent] = [
        _started("build/review"),
        _completed("build/review", **{"review.findings": [finding]}),
        LoopEndedEvent(
            node_id="build/review",
            task_id="T-1",
            flow="build",
            step_id="review",
            attempt=1,
            reason="no_blocking",
            outcome="pass",
            open_findings=[finding],
            residual="note",
        ),
    ]
    key = node_key("build/review", "T-1")
    assert reconstruct_state(first_review).residual_by_node == {key: [finding]}

    again = [*first_review, _started("build/review"), _completed("build/review", **{"review.findings": []})]
    assert reconstruct_state(again).residual_by_node == {}


def test_rounds_taken_after_a_park_are_not_spent_before_it() -> None:
    def edge(count: int) -> EdgeTakenEvent:
        return EdgeTakenEvent(
            node_id=NODE, task_id="T-1", flow="build", step_id="impl", edge="on_fail", target="fix", count=count, max=3
        )

    replay = build_replay_log([_started(), edge(1), *_parked(), _started(), edge(2)])
    assert replay.edge_counts == {f"{KEY}:on_fail": 2}
    assert replay.executions[KEY][0].spent_rounds == {f"{KEY}:on_fail": 1}


def test_a_restart_without_a_harness_keeps_the_prompt_kind_of_the_attempt() -> None:
    resumed = _started().model_copy(update={"prompt_kind": "resume"})
    bare = _started().model_copy(update={"harness": None, "model": None})

    replay = build_replay_log([resumed, bare])

    (execution,) = replay.executions[KEY]
    assert execution.prompt_kind == "resume"
