"""A pool with `intake: live` takes in what the intake admits while it runs; `dop wave refresh` does it once."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_wave import _data, _events
from test_wave_commands import GatedHarness, _invoke, _tasks, _wave_engine, _wf_file
from waits import BOUND_S, BoardReads, journaled, until

from dopflow.journal import (
    EventJournal,
    PoolEndedEvent,
    PoolIntakeEvent,
    PoolStartedEvent,
    PoolUnitAddedEvent,
    PoolUnitDroppedEvent,
    UnitRunEndedEvent,
)
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.schema import WorkflowSpec
from dopflow_yaml.provider import YamlTaskProvider

pytestmark = pytest.mark.usefixtures("pool_order")


class FailFirst(GatedHarness):
    """Fails the first session of each task in `fail`."""

    def __init__(self, *fail: str) -> None:
        super().__init__()
        self.fail = set(fail)

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        task = req.env["DOP_TASK_ID"]
        if task in self.fail:
            self.fail.discard(task)
            self.order.append(task)
            return SessionResult(ok=False, end_kind="error", error=f"impl of {task} failed")
        return await super().run(req, on_event=on_event)


def _live(tmp_path: Path, **pool: Any) -> tuple[dict[str, Any], Path]:
    data = _data()
    data["flows"]["build"][1].update({"concurrency": 1, "order": "board", "intake": "live", **pool})
    return data, _wf_file(tmp_path, data)


def _all(eng: Any, kind: type) -> list[Any]:
    return [e for p in eng.runs_dir.glob("*/events.jsonl") for e in _events(p) if isinstance(e, kind)]


def _drive(eng: Any, steps: Callable[[], Awaitable[None]], **kw: Any) -> Any:
    async def run() -> Any:
        wave = asyncio.create_task(eng.run_wave(**kw))
        await steps()
        return await asyncio.wait_for(wave, timeout=BOUND_S)

    return asyncio.run(run())


def _pool_end(outcome: Any) -> PoolEndedEvent:
    return next(e for e in _events(outcome.events_path) if isinstance(e, PoolEndedEvent))


@pytest.mark.order_free
@pytest.mark.parametrize("how", ["live", "add", "refresh"])
def test_a_board_change_another_process_makes_reaches_the_running_pool(tmp_path: Path, how: str) -> None:
    data, wf_path = _live(tmp_path, intake="live" if how == "live" else "fixed")
    board = tmp_path / "tasks.yaml"
    provider = _tasks(board, {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        YamlTaskProvider(board).set_status("T-2", "ready")  # its own provider: the pool's has the old board
        if how != "live":
            task = ["T-2"] if how == "add" else []
            res = _invoke("wave", how, *task, "--tasks", str(board), "--runs-dir", str(eng.runs_dir))
            assert res.exit_code == 0, res.output
        release.set()

    outcome = _drive(eng, steps)
    assert _pool_end(outcome).landed == ["T-1", "T-2"]


@pytest.mark.order_free
@pytest.mark.parametrize("mode", ["live", "fixed", None])
def test_a_task_that_becomes_ready_during_the_wave_runs_in_it_only_with_live_intake(
    tmp_path: Path, mode: str | None
) -> None:
    data, wf_path = _live(tmp_path, intake=mode)
    if mode is None:
        del data["flows"]["build"][1]["intake"]
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        provider.set_status("T-2", "ready")
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok, outcome.error
    assert _pool_end(outcome).landed == (["T-1", "T-2"] if mode == "live" else ["T-1"])
    (pool,) = [e for e in _events(outcome.events_path) if isinstance(e, PoolStartedEvent)]
    assert (pool.intake, pool.intake_source) == (mode or "fixed", "workflow")
    if mode == "live":
        assert provider.get_task("T-2").status == "done"  # the wave's landing moves it too


def test_a_free_lane_takes_a_new_task_while_the_other_unit_runs(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path, concurrency=2)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    started2, _release2 = harness.gate("T-2")
    _release2.set()
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.intake_poll_s = 0.1

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        provider.set_status("T-2", "ready")
        await asyncio.wait_for(started2.wait(), BOUND_S)
        release.set()

    assert _drive(eng, steps).ok


def test_a_unit_comes_back_once_its_task_passes_the_intake_again_with_its_dependants(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path, concurrency=2)
    provider = _tasks(
        tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3", "dependencies": ["T-2"]}
    )
    harness = FailFirst("T-2")
    started, release = harness.gate("T-1")
    board = BoardReads(provider)
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.intake_poll_s = 0.1

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        await until(lambda: journaled(eng.runs_dir, UnitRunEndedEvent, unit="T-3"), "T-3 ended")
        await board.more()
        assert not _all(eng, PoolUnitAddedEvent)  # T-3 is still ready, but waits for T-2
        provider.set_status("T-2", "ready")
        await until(lambda: harness.order.count("T-3") == 1, "T-3 starting")
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok, outcome.error
    assert (sorted(_pool_end(outcome).landed), _pool_end(outcome).not_landed) == (["T-1", "T-2", "T-3"], [])


def test_a_later_task_of_a_stopped_unit_does_not_run_before_the_task_it_stopped_at(tmp_path: Path) -> None:
    data, _ = _live(tmp_path, concurrency=2)
    data["units"] = {"by": "parent"}
    wf_path = _wf_file(tmp_path, data)
    provider = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "T-1"},
        {"id": "A-1", "parent_id": "A"},
        {"id": "A-2", "parent_id": "A"},
        {"id": "A-3", "parent_id": "A"},
    )
    harness = FailFirst("A-2")
    started, release = harness.gate("T-1")
    board = BoardReads(provider)
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.intake_poll_s = 0.1

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        await until(lambda: journaled(eng.runs_dir, UnitRunEndedEvent, unit="A"), "unit A ended")
        await board.more()
        assert "A-3" not in harness.order  # ready on the board all along
        refused = _invoke("wave", "refresh", "--tasks", str(tmp_path / "tasks.yaml"), "--runs-dir", str(eng.runs_dir))
        assert refused.exit_code == 1, refused.output
        provider.set_status("A-2", "ready")
        await until(lambda: "A-3" in harness.order, "A-3 starting")
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok, outcome.error
    assert sorted(_pool_end(outcome).landed) == ["A", "T-1"]
    assert {t: provider.get_task(t).status for t in ("A-1", "A-2", "A-3")} == dict.fromkeys(("A-1", "A-2", "A-3"), "done")


@pytest.mark.order_free
def test_a_failed_task_that_stays_ready_does_not_run_again_by_itself(tmp_path: Path) -> None:
    data, _ = _live(tmp_path)
    data["tasks"]["transitions"]["failure"] = {"to": "ready"}
    wf_path = _wf_file(tmp_path, data)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = FailFirst("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    outcome = asyncio.run(asyncio.wait_for(eng.run_wave(), BOUND_S))
    assert harness.order == ["T-1", "T-2"]
    assert _pool_end(outcome).not_landed == ["T-1"]


@pytest.mark.order_free
def test_a_landed_unit_runs_again_for_a_new_task_and_keeps_its_landing_across_a_resume(tmp_path: Path) -> None:
    data, _ = _live(tmp_path)
    data["units"] = {"by": "parent"}
    wf_path = _wf_file(tmp_path, data)
    provider = _tasks(
        tmp_path / "tasks.yaml",
        {"id": "A-1", "parent_id": "A"},
        {"id": "A-2", "parent_id": "A", "status": "blocked"},
    )
    harness = GatedHarness()
    started, release = harness.gate("A-1")
    started2, _ = harness.gate("A-2")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def interrupt() -> None:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), BOUND_S)
        provider.set_status("A-2", "ready")
        release.set()
        await asyncio.wait_for(started2.wait(), BOUND_S)
        wave.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wave

    asyncio.run(interrupt())
    eng2 = _wave_engine(data, tmp_path, provider, GatedHarness(), wf_path=wf_path)
    outcome = asyncio.run(asyncio.wait_for(eng2.run_wave(resume=True), BOUND_S))
    assert outcome.ok, outcome.error
    assert (_pool_end(outcome).landed, _pool_end(outcome).not_landed) == (["A"], [])
    # A-1 landed in the unit's first run, before the resume
    assert [provider.get_task(t).status for t in ("A-1", "A-2")] == ["done", "done"]


@pytest.mark.order_free
def test_a_dropped_unit_stays_out_until_it_is_added(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"}, {"id": "T-3"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        assert _invoke("wave", "drop", "T-2", "--runs-dir", str(eng.runs_dir)).exit_code == 0
        await until(lambda: journaled(eng.runs_dir, PoolUnitDroppedEvent, unit="T-2"), "T-2 dropped")
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok and _pool_end(outcome).landed == ["T-1", "T-3"]


@pytest.mark.order_free
def test_only_runs_its_one_unit_under_live_intake_also_after_a_resume(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    started, _ = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def interrupt() -> None:
        wave = asyncio.create_task(eng.run_wave(only_task="T-1"))
        await asyncio.wait_for(started.wait(), BOUND_S)
        wave.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wave

    asyncio.run(interrupt())
    eng2 = _wave_engine(data, tmp_path, provider, GatedHarness(), wf_path=wf_path)
    eng2.intake_mode = "live"
    outcome = asyncio.run(asyncio.wait_for(eng2.run_wave(resume=True), BOUND_S))
    assert outcome.ok and _pool_end(outcome).landed == ["T-1"]


@pytest.mark.order_free
@pytest.mark.parametrize("override", [None, "live"])
def test_a_resume_keeps_the_mode_the_pool_started_with_unless_it_is_given_again(
    tmp_path: Path, override: Any
) -> None:
    data, wf_path = _live(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, _ = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    eng.intake_mode = "fixed"

    async def interrupt() -> None:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), BOUND_S)
        wave.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wave

    asyncio.run(interrupt())
    provider.set_status("T-2", "ready")
    eng2 = _wave_engine(data, tmp_path, provider, GatedHarness(), wf_path=wf_path)
    eng2.intake_mode = override
    outcome = asyncio.run(asyncio.wait_for(eng2.run_wave(resume=True), BOUND_S))
    events = _events(outcome.events_path)
    (pool,) = [e for e in events if isinstance(e, PoolStartedEvent)]
    assert (pool.intake, pool.intake_source) == ("fixed", "cli")
    assert [e.intake for e in events if isinstance(e, PoolIntakeEvent)] == ([override] if override else [])
    assert _pool_end(outcome).landed == (["T-1", "T-2"] if override else ["T-1"])


@pytest.mark.order_free
def test_a_soft_stop_ends_live_intake(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        assert _invoke("stop", "--runs-dir", str(eng.runs_dir)).exit_code == 0
        provider.set_status("T-2", "ready")
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok and outcome.landed
    assert (_pool_end(outcome).landed, _pool_end(outcome).not_landed) == (["T-1"], [])


@pytest.mark.order_free
def test_wave_refresh_adds_new_units_to_a_fixed_pool(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path, intake="fixed")
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2", "status": "blocked"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)
    args = ("wave", "refresh", "--tasks", str(tmp_path / "tasks.yaml"), "--runs-dir", str(eng.runs_dir))

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)
        assert _invoke(*args).exit_code == 1
        provider.set_status("T-2", "ready")
        res = _invoke(*args)
        assert res.exit_code == 0 and "T-2: new" in res.output, res.output
        release.set()

    outcome = _drive(eng, steps)
    assert _pool_end(outcome).landed == ["T-1", "T-2"]
    (added,) = [e for e in _events(outcome.events_path) if isinstance(e, PoolUnitAddedEvent)]
    assert added.source == "refresh"


@pytest.mark.order_free
def test_a_board_that_cannot_be_read_for_new_units_leaves_the_pool_running(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def steps() -> None:
        await asyncio.wait_for(started.wait(), BOUND_S)

        def broken(query: dict[str, Any] | None = None) -> list[Any]:
            raise RuntimeError("board down")

        provider.list_tasks = broken  # type: ignore[method-assign]
        release.set()

    outcome = _drive(eng, steps)
    assert outcome.ok and _pool_end(outcome).landed == ["T-1"]


@pytest.mark.order_free
def test_live_intake_needs_a_pool_over_the_waves_units() -> None:
    data = _data()
    data["flows"]["build"][1]["items"] = "prep.note"
    data["flows"]["build"][1]["intake"] = "live"
    with pytest.raises(ValidationError, match=r"wave\.units"):
        WorkflowSpec.model_validate(data)
    data = _data()
    data["flows"]["build"][0]["intake"] = "live"
    with pytest.raises(ValidationError, match="only a pool"):
        WorkflowSpec.model_validate(data)


@pytest.mark.order_free
def test_intake_mode_is_refused_without_a_pool_and_with_only(tmp_path: Path) -> None:
    data, wf_path = _live(tmp_path)
    res = _invoke("run", str(wf_path), "--only", "T-1", "--intake-mode", "live")
    assert res.exit_code == 1 and "--only" in res.output
    data["entry"] = "unit"
    data["flows"] = {"unit": [{"use": "impl"}], "land": [{"use": "merge"}]}
    res = _invoke("run", str(_wf_file(tmp_path, data)), "--intake-mode", "live")
    assert res.exit_code == 1 and "no pool" in res.output


@pytest.mark.order_free
def test_journal_reads_a_pool_started_without_an_intake_mode(tmp_path: Path) -> None:
    from dopflow.journal import pool_passes

    journal = EventJournal(tmp_path / "w")
    journal.append(PoolStartedEvent(node_id="build/lanes", units=["T-1"]))
    assert pool_passes(journal.read_events(), "build/lanes")[0].intake == "fixed"
