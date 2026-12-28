"""`scheduler.json` follows the router's account state while a wave runs."""

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from test_wave import Execs, _data, _engine, _policy, _tasks
from waits import BOUND_S

from dopflow.engine import StepEngine
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec
from dopflow.status_view import render_status
from dopflow.testing import FakeRunnerAdapter

pytestmark = [pytest.mark.usefixtures("pool_order"), pytest.mark.order_free]


def _state(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "runs" / "scheduler.json").read_text(encoding="utf-8"))


def _account(state: dict[str, Any]) -> dict[str, Any]:
    (account,) = state["accounts"]
    return account


class Watching(FakeRunnerAdapter):
    """Sessions that run `watch` while they hold their account."""

    def __init__(self, watch: Any) -> None:
        super().__init__("claude", handler=self._run)
        self.watch = watch

    async def _run(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        await self.watch()
        return SessionResult(ok=True, session_id="s-1", text="done")


def _run(
    tmp_path: Path, watch: Any, *, router: PolicyRouter | None = None, refresh_s: float = 3600.0, sleep: Any = None
) -> None:
    tasks = _tasks(tmp_path / "tasks.yaml", {"id": "T-1"})
    wf = WorkflowSpec.model_validate(_data())
    engine: StepEngine = _engine(wf, tmp_path, tasks, Watching(watch), Execs(), router=router)  # type: ignore[arg-type]
    engine.wave_state_refresh_s = refresh_s
    if sleep is not None:
        engine.sleep_fn = sleep
    assert asyncio.run(engine.run_wave()).ok


def test_the_state_file_counts_the_accounts_a_running_node_holds(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    async def watch() -> None:
        seen.append(_state(tmp_path))

    _run(tmp_path, watch)

    (state,) = seen
    assert _account(state)["active"] == 1
    assert state["units"]["T-1"]["status"] == "running"
    assert state["updated_at"] >= state["units"]["T-1"]["since"]
    end = _state(tmp_path)
    assert _account(end)["active"] == 0 and end["stopped_at"]


class Quota(FakeRunnerAdapter):
    """A quota probe with a settable window that records the threads reading it."""

    def __init__(self) -> None:
        super().__init__("claude")
        self.window = RateWindow(seven_day_util=1.0)
        self.threads: list[int] = []

    def read_usage(self, bucket: str | None = None) -> RateWindow:
        self.threads.append(threading.get_ident())
        return self.window


def test_a_running_wave_refreshes_quota_windows_off_the_event_loop(tmp_path: Path) -> None:
    quota = Quota()
    quota.window = RateWindow(seven_day_util=0.1)
    router = PolicyRouter(_policy(), adapter_of=lambda name: quota)
    seen: list[dict[str, Any]] = []

    async def watch() -> None:
        loop_thread = threading.get_ident()
        quota.window = RateWindow(seven_day_util=0.5)  # no node starts or ends from here on
        quota.threads.clear()
        async with asyncio.timeout(BOUND_S):
            while _account(_state(tmp_path))["seven_day_util"] != 0.5:
                await asyncio.sleep(0.01)
        assert quota.threads and loop_thread not in quota.threads
        seen.append(_state(tmp_path))

    _run(tmp_path, watch, router=router, refresh_s=0.02)

    assert len(seen) == 1


def test_a_reported_window_shows_in_the_state_file_while_the_node_runs(tmp_path: Path) -> None:
    router = PolicyRouter(_policy(), adapter_of=lambda name: None)
    router.report_rate("acct", RateWindow(seven_day_util=1.0, seven_day_resets_at=1))  # reset long passed
    seen: list[dict[str, Any]] = []

    async def watch() -> None:
        router.report_rate("acct", RateWindow(seven_day_util=0.05))
        async with asyncio.timeout(BOUND_S):
            while _account(_state(tmp_path))["seven_day_util"] != 0.05:
                await asyncio.sleep(0.01)
        seen.append(_state(tmp_path))

    _run(tmp_path, watch, router=router, refresh_s=0.02)

    account = _account(seen[0])
    assert not account["blocked"] and account["active"] == 1


def test_a_blocked_account_that_takes_a_node_after_its_reset_shows_unblocked_in_dop_status(tmp_path: Path) -> None:
    now = [1000.0]
    quota = Quota()
    quota.window = RateWindow(seven_day_util=1.0, seven_day_resets_at=1060)
    router = PolicyRouter(_policy(), clock=lambda: now[0], adapter_of=lambda name: quota)
    waited: list[dict[str, Any]] = []
    running: list[tuple[dict[str, Any], str]] = []

    async def sleep(seconds: float) -> None:
        waited.append(_account(_state(tmp_path)))
        now[0] += seconds
        quota.window = RateWindow(seven_day_util=0.05, seven_day_resets_at=700_000)

    async def watch() -> None:
        state = _state(tmp_path)
        console = Console(width=300, record=True)
        console.print(render_status(tmp_path / "runs", state))
        running.append((_account(state), console.export_text()))

    _run(tmp_path, watch, router=router, sleep=sleep)

    assert waited[0]["blocked"] and waited[0]["active"] == 0
    ((account, text),) = running
    assert not account["blocked"] and account["active"] == 1 and account["seven_day_util"] == 0.05
    assert "1/5" in text and "blocked (" not in text


def test_statuses_without_a_probe_show_the_window_read_last() -> None:
    quota = Quota()
    router = PolicyRouter(_policy(), adapter_of=lambda name: quota)

    assert router.account_statuses(probe=False)[0].seven_day_util is None
    assert not quota.threads
    router.account_statuses()
    quota.threads.clear()
    status = router.account_statuses(probe=False)[0]

    assert status.seven_day_util == 1.0 and status.blocked
    assert not quota.threads
