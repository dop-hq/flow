"""Tests for deterministic pool unit-run completion ordering in the test kit, and for the
corresponding repair/review prompt and contributing rules."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import pytest
from pool_orders import one_unit_at_a_time
from test_wave import Execs, FakeHarness, _data, _engine, _events, _tasks, _wave
from waits import BOUND_S

from dopflow.engine import StepEngine
from dopflow.journal import PoolEndedEvent
from dopflow.protocols import SessionRequest, SessionResult
from dopflow.schema import PolicySpec, WorkflowSpec
from dopflow.testing import FakeRunnerAdapter, fake_adapter, pool_end_order

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _wait_for_the_units_ahead(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests assert the exact order units end in, and every unit of theirs ends by itself:
    the kit waits for the ones ordered ahead however long a loaded machine takes."""
    monkeypatch.setattr(fake_adapter, "_GRACE_S", BOUND_S)
    monkeypatch.setattr(fake_adapter, "_NAMED_GRACE_S", BOUND_S)
    init = StepEngine.__init__

    def patient(self: StepEngine, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        self.wave_poll_s = BOUND_S  # the pool's wait ends with its poll interval too

    monkeypatch.setattr(StepEngine, "__init__", patient)


# ------------------------------------------------------------------ AC #1: FakeRunnerAdapter & pool_end_order


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("forward", ["T-1", "T-2"]),
        ("reverse", ["T-2", "T-1"]),
        (["T-2", "T-1"], ["T-2", "T-1"]),
    ],
)
def test_fake_runner_adapter_fixes_concurrent_session_end_order(
    tmp_path: Path, mode: Any, expected: list[str]
) -> None:
    finished: list[str] = []

    async def handler(req: SessionRequest, _on_event: Any) -> SessionResult:
        # Make T-1 slightly faster than T-2 so reverse and explicit orders must actively hold T-1
        await asyncio.sleep(0.005 if req.env["DOP_TASK_ID"] == "T-1" else 0.02)
        return SessionResult(ok=True, session_id=f"s-{req.env['DOP_TASK_ID']}", text="done")

    adapter = FakeRunnerAdapter(handler=handler, end_order=mode)

    async def run_both() -> None:
        async def one(tid: str) -> None:
            req = SessionRequest(prompt=tid, cwd=tmp_path, model="fake-model", env={"DOP_TASK_ID": tid})
            await adapter.run(req)
            finished.append(tid)

        t1 = asyncio.create_task(one("T-1"))
        t2 = asyncio.create_task(one("T-2"))
        await asyncio.gather(t1, t2)

    asyncio.run(run_both())
    assert finished == expected, f"mode={mode!r} finished in {finished}"


def test_fake_runner_adapter_sequence_end_order_waits_for_late_starting_unit(tmp_path: Path) -> None:
    finished: list[str] = []

    async def handler(req: SessionRequest, _on_event: Any) -> SessionResult:
        return SessionResult(ok=True, session_id=f"s-{req.env['DOP_TASK_ID']}", text="done")

    adapter = FakeRunnerAdapter(handler=handler, end_order=["T-2", "T-1"])

    async def run_both() -> None:
        async def one(tid: str, start_delay: float) -> None:
            if start_delay:
                await asyncio.sleep(start_delay)
            req = SessionRequest(prompt=tid, cwd=tmp_path, model="fake-model", env={"DOP_TASK_ID": tid})
            await adapter.run(req)
            finished.append(tid)

        t1 = asyncio.create_task(one("T-1", 0.0))
        t2 = asyncio.create_task(one("T-2", 0.015))
        await asyncio.gather(t1, t2)

    asyncio.run(run_both())
    assert finished == ["T-2", "T-1"]


def test_fake_runner_adapter_explicit_reverse_waits_across_larger_timing_gap(tmp_path: Path) -> None:
    finished: list[str] = []

    async def handler(req: SessionRequest, _on_event: Any) -> SessionResult:
        await asyncio.sleep(0.01 if req.env["DOP_TASK_ID"] == "T-1" else 0.08)
        return SessionResult(ok=True, session_id=f"s-{req.env['DOP_TASK_ID']}", text="done")

    adapter = FakeRunnerAdapter(handler=handler, end_order="reverse")

    async def run_both() -> None:
        async def one(tid: str) -> None:
            req = SessionRequest(prompt=tid, cwd=tmp_path, model="fake-model", env={"DOP_TASK_ID": tid})
            await adapter.run(req)
            finished.append(tid)

        t1 = asyncio.create_task(one("T-1"))
        t2 = asyncio.create_task(one("T-2"))
        await asyncio.gather(t1, t2)

    asyncio.run(run_both())
    assert finished == ["T-2", "T-1"]


def test_running_a_pool_without_pool_order_fails_the_test_guard(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    wf = WorkflowSpec.model_validate(_data())
    with pytest.raises(AssertionError, match="pool_order"):
        _wave(_engine(wf, tmp_path, tasks, FakeHarness(), Execs()))


def test_pool_end_order_forces_forward_and_reverse_for_agent_and_exec_only_pools(tmp_path: Path) -> None:
    def run_agent_pool(order: str, sub: Path) -> list[str]:
        sub.mkdir()
        tasks = _tasks(sub / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
        wf = WorkflowSpec.model_validate(_data())
        with pool_end_order(order):
            outcome = _wave(_engine(wf, sub, tasks, FakeHarness(), Execs()))
        assert outcome.ok, outcome.error
        pool_end = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
        return pool_end.landed

    assert run_agent_pool("forward", tmp_path / "agent-fwd") == ["T-1", "T-2"]
    assert run_agent_pool("reverse", tmp_path / "agent-rev") == ["T-2", "T-1"]

    def run_exec_only_pool(order: str, sub: Path) -> list[str]:
        sub.mkdir()
        tasks = _tasks(sub / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
        data = _data()
        data["flows"]["unit"] = [{"use": "commit"}]
        wf = WorkflowSpec.model_validate(data)
        with pool_end_order(order):
            outcome = _wave(_engine(wf, sub, tasks, FakeHarness(), Execs()))
        assert outcome.ok, outcome.error
        pool_end = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
        return pool_end.landed

    assert run_exec_only_pool("forward", tmp_path / "exec-fwd") == ["T-1", "T-2"]
    assert run_exec_only_pool("reverse", tmp_path / "exec-rev") == ["T-2", "T-1"]


# ------------------------------------------------------------------ one order for a pool of one unit at a time


@pytest.mark.order_free
def test_a_test_marked_order_free_runs_once_with_units_ending_forward(pool_order: str) -> None:
    assert pool_order == "forward"


def test_the_order_free_guard_fails_once_a_pool_runs_two_units_at_once(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    wf = WorkflowSpec.model_validate(_data())  # its pool runs two units at once
    with pytest.raises(pytest.fail.Exception, match="order_free.*T-1 and T-2 ran at once"), one_unit_at_a_time():
        assert _wave(_engine(wf, tmp_path, tasks, FakeHarness(), Execs())).ok


def test_the_order_free_guard_fails_on_two_adapter_sessions_at_once_outside_a_pool(tmp_path: Path) -> None:
    both = asyncio.Barrier(2)

    async def handler(req: SessionRequest, _on_event: Any) -> SessionResult:
        await both.wait()
        return SessionResult(ok=True, session_id="s", text="done")

    adapter = FakeRunnerAdapter(handler=handler)

    async def run_both() -> None:
        requests = [
            SessionRequest(prompt=t, cwd=tmp_path, model="fake-model", env={"DOP_TASK_ID": t}) for t in ("T-1", "T-2")
        ]
        await asyncio.wait_for(asyncio.gather(*map(adapter.run, requests)), BOUND_S)

    with pytest.raises(pytest.fail.Exception, match="T-1 and T-2 ran at once"), one_unit_at_a_time():
        asyncio.run(run_both())


def test_the_order_free_guard_passes_a_pool_that_runs_one_unit_at_a_time(tmp_path: Path) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    data = _data()
    data["flows"]["build"][1]["concurrency"] = 1
    with one_unit_at_a_time():
        assert _wave(_engine(WorkflowSpec.model_validate(data), tmp_path, tasks, FakeHarness(), Execs())).ok


def test_engine_and_schemas_gain_no_pool_end_order_setting() -> None:
    engine_params = set(inspect.signature(StepEngine.__init__).parameters)
    assert not any("end_order" in name or "finish_order" in name for name in engine_params)
    assert "end_order" not in WorkflowSpec.model_fields
    assert "end_order" not in PolicySpec.model_fields


# ------------------------------------------------------------------ AC #2: fixed-order assertion fails in one order


@pytest.mark.parametrize("assumed_order", [["T-1", "T-2", "T-3"], ["T-2", "T-1", "T-3"]])
def test_a_fixed_order_assertion_on_landed_units_fails_in_one_of_the_two_orders_every_time(
    tmp_path: Path, assumed_order: list[str]
) -> None:
    for trial in range(3):
        landed: dict[str, list[str]] = {}
        results: dict[str, bool] = {}
        for order in ("forward", "reverse"):
            sub = tmp_path / f"trial-{trial}-{order}"
            sub.mkdir()
            tasks = _tasks(sub / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
            wf = WorkflowSpec.model_validate(_data())
            with pool_end_order(order):
                outcome = _wave(_engine(wf, sub, tasks, FakeHarness(), Execs()))
            assert outcome.ok, outcome.error
            pool_end = next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))
            landed[order] = pool_end.landed
            results[order] = pool_end.landed == assumed_order
        assert landed["forward"] != landed["reverse"], f"trial {trial}: {landed}"
        assert not (results["forward"] and results["reverse"]), f"trial {trial}: {results}"


# ------------------------------------------------------------------ AC #3: repair prompts


@pytest.mark.parametrize("prompt_name", ["repair-base.md", "repair-lane.md"])
def test_repair_prompts_tell_the_agent_to_check_the_failing_test_file_for_the_same_cause(
    prompt_name: str,
) -> None:
    text = (ROOT / "prompts" / prompt_name).read_text(encoding="utf-8").lower()
    assert "same cause" in text
    assert "file" in text


# ------------------------------------------------------------------ AC #4: docs/contributing and review prompt


def test_contributing_and_review_prompt_enforce_order_independent_concurrent_unit_tests() -> None:
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8").lower()
    assert "sets or sorted" in contributing or ("set" in contributing and "sorted" in contributing)
    assert "pool" in contributing or "concurrent" in contributing or "at once" in contributing

    review = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8").lower()
    assert "sorted" in review or "order" in review
    assert "concurrent" in review or "at once" in review or "pool" in review
