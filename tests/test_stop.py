"""`dop stop` ends a running wave or scheduler: softly (running units finish and land, no waiting one
starts), at once with `--now`, and `--undo` takes a soft stop back; the first Ctrl-C of an attached
run is the soft stop, the second cancels."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from test_wave import _data, _events
from test_wave_commands import GatedHarness, _invoke, _tasks, _wave_engine, _wf_file
from waits import BOUND_S, journaled, until

from dopflow.cli import _until_signal
from dopflow.engine.nodes import default_exec_runner
from dopflow.harnesses.base import default_process_spawner
from dopflow.journal import (
    STATE_FILE,
    PoolEndedEvent,
    PoolStoppingEvent,
    UnitRunEndedEvent,
    read_state,
)
from dopflow.processes import process_identity
from dopflow.scheduler import Scheduler
from dopflow.stops import request_stop, stop_requested

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


async def _stopping(runs_dir: Path, stopping: bool) -> None:
    """Return once the running pool journaled that it stops, or no longer does."""
    what = f"the pool's stopping={stopping}"
    await until(lambda: journaled(runs_dir, PoolStoppingEvent, stopping=stopping), what)


def _one_lane(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    data = _data()
    data["flows"]["build"][1].update(concurrency=1, order="board")
    return data, _wf_file(tmp_path, data)


def test_dop_stop_lets_the_running_unit_land_and_the_wave_land_without_the_waiting_ones(tmp_path: Path) -> None:
    data, wf_path = _one_lane(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        res = _invoke("stop", "--runs-dir", str(eng.runs_dir))
        assert res.exit_code == 0, res.output
        assert "T-1" in res.output and "T-2" in res.output
        await _stopping(eng.runs_dir, True)
        assert (read_state(eng.runs_dir) or {})["stopping"] is True
        release.set()
        return await asyncio.wait_for(wave, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok and outcome.landed, outcome.error
    assert harness.order == ["T-1"]
    events = _events(outcome.events_path)
    (stopping,) = [e for e in events if isinstance(e, PoolStoppingEvent)]
    assert stopping.stopping
    ended = next(e for e in events if isinstance(e, PoolEndedEvent))
    assert (ended.landed, ended.not_landed) == (["T-1"], ["T-2"])
    t2 = next(e for e in events if isinstance(e, UnitRunEndedEvent) and e.unit == "T-2")
    assert t2.status == "not_started" and "dop stop" in (t2.error or "")
    assert provider.get_task("T-2").status == "ready"


def test_dop_stop_undo_lets_waiting_units_start_again(tmp_path: Path) -> None:
    data, wf_path = _one_lane(tmp_path)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        none = _invoke("stop", "--undo", "--runs-dir", str(eng.runs_dir))
        assert none.exit_code == 1, none.output
        assert _invoke("stop", "--runs-dir", str(eng.runs_dir)).exit_code == 0
        await _stopping(eng.runs_dir, True)
        assert _invoke("stop", "--undo", "--runs-dir", str(eng.runs_dir)).exit_code == 0
        await _stopping(eng.runs_dir, False)
        release.set()
        return await asyncio.wait_for(wave, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    assert harness.order == ["T-1", "T-2"]
    assert [e.stopping for e in _events(outcome.events_path) if isinstance(e, PoolStoppingEvent)] == [True, False]


def test_dop_stop_leaves_a_pool_over_a_declared_output_running(tmp_path: Path) -> None:
    data, _ = _one_lane(tmp_path)
    data["modules"]["prepare"]["outputs"] = ["prep.note"]
    data["flows"]["build"].insert(
        2, {"id": "again", "type": "pool", "items": "lanes.not_landed", "run": "unit"}
    )
    wf_path = _wf_file(tmp_path, data)
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness, wf_path=wf_path)

    async def run() -> Any:
        wave = asyncio.create_task(eng.run_wave())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        assert _invoke("stop", "--runs-dir", str(eng.runs_dir)).exit_code == 0
        await _stopping(eng.runs_dir, True)
        release.set()
        return await asyncio.wait_for(wave, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert outcome.ok, outcome.error
    assert harness.order == ["T-1", "T-2"]  # the second pool's work belongs to finishing the wave


def test_a_stopped_scheduler_finishes_running_units_and_starts_no_other(tmp_path: Path) -> None:
    data = _data()
    data["entry"] = "unit"
    data["flows"] = {"unit": [{"use": "impl"}], "land": [{"use": "merge"}]}
    provider = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"}, {"id": "T-2"})
    harness = GatedHarness()
    started, release = harness.gate("T-1")
    eng = _wave_engine(data, tmp_path, provider, harness)
    scheduler = Scheduler(eng, tasks=provider, concurrency=1, move_poll_s=0.05)

    async def run() -> Any:
        job = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(started.wait(), timeout=BOUND_S)
        res = _invoke("stop", "--runs-dir", str(eng.runs_dir))
        assert res.exit_code == 0, res.output
        release.set()
        return await asyncio.wait_for(job, timeout=BOUND_S)

    outcome = asyncio.run(run())
    assert harness.order == ["T-1"]
    assert [u.unit_id for u in outcome.units] == ["T-1"]
    assert "dop stop" in outcome.stop_reason


def test_a_stop_request_holds_for_the_process_it_names_only(tmp_path: Path) -> None:
    state = {"pid": os.getpid(), "started_at": "2026-12-16T10:00:00Z"}
    request_stop(tmp_path, state)
    assert stop_requested(tmp_path, pid=os.getpid(), started_at="2026-12-16T10:00:00Z")
    assert not stop_requested(tmp_path, pid=os.getpid(), started_at="2026-12-16T11:00:00Z")
    assert not stop_requested(tmp_path, pid=1, started_at="2026-12-16T10:00:00Z")


def test_dop_stop_refuses_without_a_running_process_or_with_one_that_predates_it(tmp_path: Path) -> None:
    res = _invoke("stop", "--runs-dir", str(tmp_path))
    assert res.exit_code == 1 and "running" in res.output
    state = {"pid": os.getpid(), "wave": "w", "started_at": "x", "units": {}}
    (tmp_path / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
    old = _invoke("stop", "--runs-dir", str(tmp_path))
    assert old.exit_code == 1 and "predates" in old.output and "--now" in old.output
    both = _invoke("stop", "--now", "--undo", "--runs-dir", str(tmp_path))
    assert both.exit_code == 1


def test_dop_stop_now_terminates_the_running_process(tmp_path: Path) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        state = {"pid": proc.pid, "process": process_identity(proc.pid), "started_at": "x", "units": {}}
        (tmp_path / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        res = _invoke("stop", "--now", "--runs-dir", str(tmp_path))
        assert res.exit_code == 0, res.output
        assert "dop resume" in res.output
        assert proc.wait(timeout=BOUND_S) == -signal.SIGTERM
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("identity", ["another-boot:1", None])
def test_dop_stop_now_spares_a_process_that_took_over_the_pid(tmp_path: Path, identity: str | None) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        state = {"pid": proc.pid, "process": identity, "started_at": "x", "units": {}}
        (tmp_path / STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
        res = _invoke("stop", "--now", "--runs-dir", str(tmp_path))
        # an identity that differs shows the recorded process gone; without one the command line tells
        refusal = "no wave or scheduler is running" if identity else str(proc.pid)
        assert res.exit_code == 1 and refusal in res.output
        # a SIGTERM sent before would name the exit: the process was still running
        proc.kill()
        assert proc.wait(timeout=BOUND_S) == -signal.SIGKILL
    finally:
        proc.kill()
        proc.wait()


def test_the_first_sigint_stops_softly_and_the_second_cancels() -> None:
    soft: list[int] = []

    async def run() -> Any:
        async def work() -> str:
            os.kill(os.getpid(), signal.SIGINT)
            await until(lambda: soft, "the soft stop")
            assert soft == [1]  # still running after the first
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.sleep(BOUND_S)
            return "not cancelled"

        def stop() -> bool:
            soft.append(1)
            return True

        return await _until_signal(work(), soft_stop=stop)

    assert asyncio.run(run()) is None
    assert soft == [1]


def test_sigterm_and_a_refused_soft_stop_cancel_at_once() -> None:
    async def run(sig: signal.Signals) -> Any:
        async def work() -> str:
            os.kill(os.getpid(), sig)
            await asyncio.sleep(BOUND_S)
            return "not cancelled"

        return await _until_signal(work(), soft_stop=lambda: sig == signal.SIGTERM)

    assert asyncio.run(run(signal.SIGTERM)) is None
    assert asyncio.run(run(signal.SIGINT)) is None


def _gone(pid: int) -> bool:
    end = time.monotonic() + BOUND_S
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (ProcessLookupError, FileNotFoundError):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("kind", ["exec", "runner"])
def test_a_node_process_runs_in_its_own_session_and_ends_with_its_children_on_cancel(tmp_path: Path, kind: str) -> None:
    pids = tmp_path / "pids"
    script = f"sleep 60 & echo $$ $! > {pids}.tmp; mv {pids}.tmp {pids}; wait"

    async def run() -> tuple[int, int]:
        job = asyncio.ensure_future(
            default_exec_runner(script, tmp_path, {})
            if kind == "exec"
            else default_process_spawner(["sh", "-c", script], cwd=tmp_path, env={})
        )
        await until(pids.exists, "the processes of the node")
        shell, child = (int(p) for p in pids.read_text().split())
        assert os.getsid(shell) != os.getsid(0)  # a Ctrl-C in dopflow's terminal does not reach it
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        return shell, child

    shell, child = asyncio.run(run())
    assert _gone(shell) and _gone(child)
