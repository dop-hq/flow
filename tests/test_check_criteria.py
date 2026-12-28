"""Checking met acceptance criteria on the board through the task provider."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from dopflow.engine import ExecResult, StepEngine
from dopflow.engine.context import _task_context
from dopflow.journal import BoardTransitionEvent, EventJournal, LandedHeldEvent
from dopflow.outputs import OutputError, validate_value
from dopflow.protocols import Task
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeTaskProvider, FakeWorkspaceProvider

CRITERIA = [
    {"kind": "ac", "index": 1, "met": True, "evidence": "t"},
    {"kind": "ac", "index": 2, "met": False, "evidence": "t"},
    {"kind": "ac", "index": 3, "met": True, "evidence": "t"},
    {"kind": "dod", "index": 2, "met": True, "evidence": "t"},
]


def _task(*, human: bool = False, human_checked: bool = False) -> Task:
    return Task(
        id="TASK-0001",
        title="T",
        status="ready",
        criteria=[
            {"number": 1, "text": "first"},
            {"number": 2, "text": "(human) second" if human else "second", "checked": human_checked},
            {"number": 3, "text": "third"},
        ],
        dod=[
            {"number": 1, "text": "docs"},
            {"number": 2, "text": "(human) lint" if human else "lint", "checked": human_checked},
        ],
    )


def _run(tmp_path: Path, provider: FakeTaskProvider, *, cmd: str = "true", criteria: Any = CRITERIA) -> Any:
    out = {"review.findings": [], "review.criteria": criteria}
    script = tmp_path / "out.json"
    script.write_text(json.dumps(out), encoding="utf-8")
    review = {"type": "exec", "cmd": f"cat {script}", "outputs": ["review.findings", "review.criteria"]}
    steps = [{"use": "review"}] + ([{"use": "gate"}] if cmd != "true" else [])
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "modules": {"review": review, "gate": {"type": "exec", "cmd": cmd}},
            "flows": {"build": steps},
        }
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"), tasks=provider
    )
    return asyncio.run(engine.run(only_task="TASK-0001"))


def test_met_items_are_checked_after_an_ok_run(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    assert _run(tmp_path, provider).ok
    assert provider.checked_criteria == [("TASK-0001", [1, 3], [2])]
    assert provider.get_task("TASK-0001").status == "in_review"


def test_provider_without_capability_is_not_asked(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()], capabilities={"can_create", "can_sync"})
    assert "can_check_criteria" not in provider.capabilities
    assert _run(tmp_path, provider).ok
    assert provider.checked_criteria == []


def test_a_failed_run_checks_nothing(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    assert not _run(tmp_path, provider, cmd="false").ok
    assert provider.checked_criteria == []


def test_malformed_criteria_fail_the_review_node(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    outcome = _run(tmp_path, provider, criteria=[{"kind": "x", "index": 1}])
    assert not outcome.ok
    assert provider.checked_criteria == []
    with pytest.raises(OutputError, match="review.criteria"):
        validate_value("review.criteria", {"not": "a list"})


def test_prompt_numbers_criteria_as_the_provider_does() -> None:
    task = Task(
        id="T",
        title="t",
        criteria=[{"number": 2, "text": "a"}, {"number": 5, "text": "(human) b", "verifier": "human"}],
        dod=[{"number": 4, "text": "d", "checked": True}],
    )
    ctx = _task_context(task, fresh=True, outputs={})
    assert ctx["task"]["criteria"] == "#2 [verifier: agent] a\n#5 [verifier: human] (human) b"
    assert ctx["task"]["dod"] == "#4 [verifier: agent] d"
    assert ctx["unit"]["criteria"] == ctx["task"]["criteria"] and ctx["unit"]["dod"] == ctx["task"]["dod"]


def test_plain_strings_become_items_numbered_by_position() -> None:
    task = Task(id="T", title="t", criteria=["a", "(human) b"], dod=["d"])
    assert [(i.number, i.text, i.checked, i.verifier) for i in task.criteria] == [
        (1, "a", False, "agent"),
        (2, "(human) b", False, "human"),
    ]
    assert _task_context(task, fresh=True, outputs={})["task"]["dod"] == "#1 [verifier: agent] d"
    mapped = Task(id="T", title="t", dod=[{"text": "(human) sign off"}, {"text": "x", "verifier": "human"}])
    assert [(i.number, i.verifier) for i in mapped.dod] == [(1, "human"), (2, "human")]


def test_unknown_indexes_are_dropped_and_a_board_error_keeps_the_run_ok(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    crit = [{"kind": "ac", "index": 7, "met": True}, {"kind": "dod", "index": 9, "met": True}]
    assert _run(tmp_path, provider, criteria=crit).ok
    assert provider.checked_criteria == []

    class FailingCriteria(FakeTaskProvider):
        def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
            raise RuntimeError("boom")

    provider2 = FailingCriteria([_task()])
    sub = tmp_path / "b"
    sub.mkdir()
    assert _run(sub, provider2).ok
    assert provider2.get_task("TASK-0001").status == "in_review"
    notes = provider2.get_task("TASK-0001").meta.get("notes", [])
    assert any("checking criteria failed: boom" in note for note in notes)


def test_human_criterion_is_never_checked_and_run_ends_ok(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True)])
    every = [
        {"kind": "ac", "index": i, "met": True, "evidence": "t"} for i in (1, 2, 3)
    ] + [{"kind": "dod", "index": i, "met": True, "evidence": "t"} for i in (1, 2)]
    outcome = _run(tmp_path, provider, criteria=every)
    assert outcome.ok
    assert provider.checked_criteria == [("TASK-0001", [1, 3], [1])]
    events = outcome.events_path.read_text(encoding="utf-8")
    opened = [json.loads(line) for line in events.splitlines() if "open_human_criteria" in line]
    assert [e["items"] for e in opened] == [["ac #2 (human) second", "dod #2 (human) lint"]]


def test_human_items_already_checked_on_the_board_are_not_journaled_as_open(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True, human_checked=True)])
    outcome = _run(tmp_path, provider)
    assert outcome.ok
    assert "open_human_criteria" not in outcome.events_path.read_text(encoding="utf-8")


# ------------------------------------------------------------------ criteria-gated landing


def _run_landed(
    tmp_path: Path,
    provider: FakeTaskProvider,
    *,
    criteria: Any,
    task_id: str = "TASK-0001",
) -> Any:
    out = {"review.findings": [], "review.criteria": criteria}
    script = tmp_path / "out.json"
    script.write_text(json.dumps(out), encoding="utf-8")
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {"transitions": {"landed": {"to": "done"}}},
            "modules": {
                "review": {"type": "exec", "cmd": f"cat {script}", "outputs": ["review.findings", "review.criteria"]},
                "merge": {"type": "exec", "cmd": "true"},
            },
            "flows": {"build": [{"use": "review"}], "land": [{"use": "merge"}]},
        }
    )
    engine = StepEngine(
        wf, runs_dir=tmp_path / "runs", workspace=FakeWorkspaceProvider(tmp_path / "ws"), tasks=provider
    )
    return asyncio.run(engine.run(only_task=task_id))


def _all_met_for_task(*, human: bool = False) -> list[dict[str, Any]]:
    items = [
        {"kind": "ac", "index": 1, "met": True, "evidence": "t"},
        {"kind": "ac", "index": 3, "met": True, "evidence": "t"},
        {"kind": "dod", "index": 1, "met": True, "evidence": "t"},
    ]
    if not human:
        items.append({"kind": "ac", "index": 2, "met": True, "evidence": "t"})
        items.append({"kind": "dod", "index": 2, "met": True, "evidence": "t"})
    return items


def test_single_run_landed_holds_in_success_with_open_human_criteria(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True)])
    # Even if review erroneously marks human items met, they remain open.
    every = [
        {"kind": "ac", "index": i, "met": True, "evidence": "t"} for i in (1, 2, 3)
    ] + [{"kind": "dod", "index": i, "met": True, "evidence": "t"} for i in (1, 2)]
    outcome = _run_landed(tmp_path, provider, criteria=every)
    assert outcome.ok and outcome.landed
    assert provider.checked_criteria == [("TASK-0001", [1, 3], [1])]
    task = provider.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    assert any("ac #2 (human) second" in n and "dod #2 (human) lint" in n for n in notes)
    board_events = [
        ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, BoardTransitionEvent)
    ]
    assert board_events[-1].task_event == "success" and board_events[-1].status == "in_review"


def test_single_run_landed_holds_in_success_with_unmet_agent_criteria(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    outcome = _run_landed(tmp_path, provider, criteria=CRITERIA)  # ac #2 met: False, dod #1 omitted
    assert outcome.ok and outcome.landed
    assert provider.checked_criteria == [("TASK-0001", [1, 3], [2])]
    task = provider.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    assert any("ac #2 second" in n and "dod #1 docs" in n for n in notes)
    board_events = [
        ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, BoardTransitionEvent)
    ]
    assert board_events[-1].task_event == "success" and board_events[-1].status == "in_review"


def test_single_run_landed_applies_done_when_all_criteria_satisfied(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True, human_checked=True)])
    outcome = _run_landed(tmp_path, provider, criteria=_all_met_for_task(human=True))
    assert outcome.ok and outcome.landed
    assert provider.checked_criteria == [("TASK-0001", [1, 3], [1])]
    assert provider.get_task("TASK-0001").status == "done"
    board_events = [
        ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, BoardTransitionEvent)
    ]
    assert board_events[-1].task_event == "landed" and board_events[-1].status == "done"


def test_single_run_landed_same_rule_without_can_check_criteria(tmp_path: Path) -> None:
    caps = {"can_create", "can_sync"}

    # All satisfied: agent items met in review.criteria, human items checked on board -> done
    sub_ok = tmp_path / "ok"
    sub_ok.mkdir()
    provider_ok = FakeTaskProvider([_task(human=True, human_checked=True)], capabilities=caps)
    outcome_ok = _run_landed(sub_ok, provider_ok, criteria=_all_met_for_task(human=True))
    assert outcome_ok.ok and outcome_ok.landed
    assert provider_ok.checked_criteria == []
    assert provider_ok.get_task("TASK-0001").status == "done"

    # Unchecked human item -> held in success, note names only the open items (not met agent items)
    sub_open = tmp_path / "open"
    sub_open.mkdir()
    provider_open = FakeTaskProvider([_task(human=True, human_checked=False)], capabilities=caps)
    outcome_open = _run_landed(sub_open, provider_open, criteria=_all_met_for_task(human=True))
    assert outcome_open.ok and outcome_open.landed
    assert provider_open.checked_criteria == []
    task = provider_open.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    assert any("ac #2 (human) second" in n and "dod #2 (human) lint" in n for n in notes)
    assert not any("ac #1 first" in n for n in notes)


def _run_wave_criteria(
    tmp_path: Path,
    provider: FakeTaskProvider,
    criteria_by_task: dict[str, list[dict[str, Any]]],
    *,
    before_wave_land: Any = None,
    fail_wave_merge: list[bool] | None = None,
    resume: bool = False,
) -> Any:
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "wave-crit",
            "entry": "build",
            "scheduler": {"land": "land"},
            "tasks": {"transitions": {"landed": {"to": "done"}}},
            "modules": {
                "review": {
                    "type": "exec",
                    "cmd": "review {{task.id}}",
                    "outputs": ["review.findings", "review.criteria"],
                },
                "after_pool": {"type": "exec", "cmd": "after_pool"},
                "merge": {"type": "exec", "cmd": "merge {{lane.name}}"},
            },
            "flows": {
                "build": [
                    {"id": "lanes", "type": "pool", "concurrency": 2, "items": "wave.units", "run": "unit"},
                    {"use": "after_pool"},
                ],
                "unit": [{"use": "review"}],
                "land": [{"use": "merge"}],
            },
        }
    )

    async def exec_runner(cmd: str, cwd: Path, env: dict[str, str], **_: Any) -> ExecResult:
        if cmd.startswith("review "):
            tid = cmd.split()[1]
            out = {"review.findings": [], "review.criteria": criteria_by_task.get(tid, [])}
            return ExecResult(0, stdout=json.dumps(out))
        if cmd == "after_pool":
            if before_wave_land is not None:
                before_wave_land()
            return ExecResult(0)
        if cmd.startswith("merge ") and cwd.name.startswith("wave-") and fail_wave_merge and fail_wave_merge.pop(0):
            return ExecResult(1, stderr="merge conflict")
        return ExecResult(0)

    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", shared=False),
        tasks=provider,
        exec_runner=exec_runner,
    )
    return asyncio.run(engine.run_wave(resume=resume))


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_skips_landed_with_open_human_criteria(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True)])
    outcome = _run_wave_criteria(tmp_path, provider, {"TASK-0001": _all_met_for_task(human=True)})
    assert outcome.ok and outcome.landed, outcome.error
    task = provider.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    assert any(
        f"wave run {outcome.run_id} landed" in n and "ac #2 (human) second" in n and "dod #2 (human) lint" in n
        for n in notes
    )
    wave_events = EventJournal(outcome.events_path.parent).read_events()
    assert not any(isinstance(ev, BoardTransitionEvent) and ev.task_event == "landed" for ev in wave_events)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_skips_landed_with_unmet_agent_criteria(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    outcome = _run_wave_criteria(tmp_path, provider, {"TASK-0001": CRITERIA})
    assert outcome.ok and outcome.landed, outcome.error
    task = provider.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    assert any(
        f"wave run {outcome.run_id} landed" in n and "ac #2 second" in n and "dod #1 docs" in n
        for n in notes
    )


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_applies_landed_when_human_checks_criteria_before_wave_land(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task(human=True)])

    def human_checks_board() -> None:
        t = provider.get_task("TASK-0001")
        assert t.status == "in_review"
        for item in (*t.criteria, *t.dod):
            if item.verifier == "human":
                item.checked = True

    outcome = _run_wave_criteria(
        tmp_path, provider, {"TASK-0001": _all_met_for_task(human=True)}, before_wave_land=human_checks_board
    )
    assert outcome.ok and outcome.landed, outcome.error
    assert provider.get_task("TASK-0001").status == "done"


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_applies_landed_when_all_criteria_met(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()])
    outcome = _run_wave_criteria(tmp_path, provider, {"TASK-0001": _all_met_for_task(human=False)})
    assert outcome.ok and outcome.landed, outcome.error
    assert provider.get_task("TASK-0001").status == "done"


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_same_rule_without_can_check_criteria(tmp_path: Path) -> None:
    caps = {"can_create", "can_sync"}

    # All agent items met in review.criteria, human items checked before wave land -> done
    sub_ok = tmp_path / "ok"
    sub_ok.mkdir()
    provider_ok = FakeTaskProvider([_task(human=True)], capabilities=caps)

    def human_checks_board() -> None:
        t = provider_ok.get_task("TASK-0001")
        # Agent items are still unchecked on the board because provider lacks can_check_criteria
        assert not any(i.checked for i in (*t.criteria, *t.dod))
        for item in (*t.criteria, *t.dod):
            if item.verifier == "human":
                item.checked = True

    outcome_ok = _run_wave_criteria(
        sub_ok, provider_ok, {"TASK-0001": _all_met_for_task(human=True)}, before_wave_land=human_checks_board
    )
    assert outcome_ok.ok and outcome_ok.landed, outcome_ok.error
    assert provider_ok.checked_criteria == []
    assert provider_ok.get_task("TASK-0001").status == "done"

    # Human items left open -> stays in_review, note names ONLY open human items (not met agent items)
    sub_open = tmp_path / "open"
    sub_open.mkdir()
    provider_open = FakeTaskProvider([_task(human=True)], capabilities=caps)
    outcome_open = _run_wave_criteria(sub_open, provider_open, {"TASK-0001": _all_met_for_task(human=True)})
    assert outcome_open.ok and outcome_open.landed, outcome_open.error
    task = provider_open.get_task("TASK-0001")
    assert task.status == "in_review"
    notes = task.meta.get("notes", [])
    wave_notes = [n for n in notes if f"wave run {outcome_open.run_id} landed" in n]
    assert len(wave_notes) == 1
    assert "ac #2 (human) second" in wave_notes[0] and "dod #2 (human) lint" in wave_notes[0]
    assert "ac #1 first" not in wave_notes[0]


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_resume_preserves_met_criteria_without_can_check_criteria(tmp_path: Path) -> None:
    provider = FakeTaskProvider([_task()], capabilities={"can_create", "can_sync"})
    first = _run_wave_criteria(
        tmp_path, provider, {"TASK-0001": _all_met_for_task(human=False)}, fail_wave_merge=[True]
    )
    assert not first.ok and not first.landed
    resumed = _run_wave_criteria(
        tmp_path, provider, {"TASK-0001": _all_met_for_task(human=False)}, resume=True
    )
    assert resumed.ok and resumed.landed, resumed.error
    assert provider.get_task("TASK-0001").status == "done"


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_does_not_reuse_stale_verdict_from_earlier_wave_run(tmp_path: Path) -> None:
    caps = {"can_create", "can_sync"}
    # Wave 1: all agent criteria met -> landed and done
    provider1 = FakeTaskProvider([_task()], capabilities=caps)
    first = _run_wave_criteria(tmp_path, provider1, {"TASK-0001": _all_met_for_task(human=False)})
    assert first.ok and first.landed, first.error
    assert provider1.get_task("TASK-0001").status == "done"

    # Wave 2 (same runs_dir, same task id, re-opened): review reports nothing met -> must stay in_review
    provider2 = FakeTaskProvider([_task()], capabilities=caps)
    second = _run_wave_criteria(tmp_path, provider2, {"TASK-0001": []})
    assert second.ok and second.landed, second.error
    assert provider2.get_task("TASK-0001").status == "in_review"
    held = [ev for ev in EventJournal(second.events_path.parent).read_events() if isinstance(ev, LandedHeldEvent)]
    assert len(held) == 1 and held[0].task_id == "TASK-0001" and held[0].noted is True
    assert "ac #1 first" in held[0].items


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_wave_landing_journals_landed_held_even_without_note_or_comment_support(tmp_path: Path) -> None:
    class MuteTasks(FakeTaskProvider):
        append_note = None  # type: ignore[assignment]

    provider = MuteTasks([_task(human=True)], capabilities={"can_create", "can_sync"})
    outcome = _run_wave_criteria(tmp_path, provider, {"TASK-0001": _all_met_for_task(human=True)})
    assert outcome.ok and outcome.landed, outcome.error
    assert provider.get_task("TASK-0001").status == "in_review"
    held = [ev for ev in EventJournal(outcome.events_path.parent).read_events() if isinstance(ev, LandedHeldEvent)]
    assert len(held) == 1
    assert held[0].task_id == "TASK-0001"
    assert held[0].items == ["ac #2 (human) second", "dod #2 (human) lint"]
    assert held[0].noted is False
    assert held[0].error is None
