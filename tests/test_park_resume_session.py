"""`dop resume` after `on_fail: {park: true}` goes on from the route and session the parked attempt
left, as a rerun that did not park does."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from test_limit_retry import Clock
from test_resume_prompt import _Run, _two_accounts, _wf

from dopflow.engine import ExecResult, StepEngine
from dopflow.protocols import EventCallback, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec


def _wf_park(session: str = "resume", *, edge: str | None = None) -> WorkflowSpec:
    """`impl` with a parking `on_fail`; with `edge`, `rev` sends the walk back to it under that `session`."""
    raw = _wf(session=edge or "resume").model_dump(by_alias=True, exclude_unset=True)
    raw["modules"]["impl"]["session"] = session
    raw["modules"]["fix"] = {"type": "exec", "cmd": "repair"}
    impl: dict[str, Any] = {"use": "impl", "on_fail": {"call": "fix", "max": 2, "park": True}}
    raw["flows"]["build"] = [impl, *(raw["flows"]["build"][1:] if edge else [])]
    return WorkflowSpec.model_validate(raw)


async def _failing_exec(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
    return ExecResult(1)


def _parking_engine(r: _Run, router: PolicyRouter | None = None) -> StepEngine:
    engine = r.engine(router)
    engine.exec_runner = _failing_exec
    engine.tasks.capabilities = frozenset()  # type: ignore[union-attr, misc]  # a park asks whether to comment
    return engine


class _Parking(_Run):
    """Fails the agent sessions numbered in `failing` (1 is the first of `impl`), and every repair."""

    def __init__(self, *args: Any, failing: set[int], **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.failing = failing

    def impl(self) -> list[SessionRequest]:
        return [q for q in self.requests if not q.prompt.startswith("REVIEW")]

    async def handler(self, req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        res = await super().handler(req, on_event)
        if not req.prompt.startswith("REVIEW") and len(self.impl()) in self.failing:
            return SessionResult(ok=False, session_id=res.session_id, error="boom")
        return res

    def park_and_resume(self, router: PolicyRouter | None = None, **kw: Any) -> None:
        for parks in (True, False):
            engine = _parking_engine(self, router)
            for name, value in kw.items():
                setattr(engine, name, value)
            outcome = asyncio.run(engine.run(only_task="TASK-41"))
            assert outcome.ok is not parks, outcome.error


@pytest.mark.parametrize("session", ["resume", "fresh"])
def test_resume_after_a_park_goes_on_as_the_module_session_says(tmp_path: Path, session: str) -> None:
    r = _Parking(tmp_path, _wf_park(session), [], failing={1})
    r.park_and_resume()
    second = r.impl()[1]
    resumed = session == "resume"
    assert second.resume_session_id == ("impl-1" if resumed else None)
    assert second.prompt.startswith("FOLLOW") is resumed


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_resume_after_a_park_keeps_the_account_the_parked_attempt_moved_to(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    router = _two_accounts(clock)
    r = _Parking(tmp_path, _wf_park(edge="resume"), ["first round", ""], failing={2}, sleep_fn=clock.sleep)
    original = r.handler

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("REVIEW") and len(r.impl()) == 1:  # acct-a is blocked from here on
            router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
        return await original(req, on_event)

    r.handler = handler  # type: ignore[method-assign]
    r.park_and_resume(router, on_harness_switch=mode)
    impl = r.impl()
    assert impl[1].resume_session_id is None  # the move to acct-b starts a session of its own
    session_b = f"impl-{r.requests.index(impl[1]) + 1}"
    assert impl[2].resume_session_id == session_b
    assert impl[2].prompt.startswith("FOLLOW")


def test_resume_after_a_park_does_not_apply_the_edge_session_the_parked_attempt_took(tmp_path: Path) -> None:
    r = _Parking(tmp_path, _wf_park(edge="fresh"), ["first round", ""], failing={2})
    r.park_and_resume()
    impl = r.impl()
    assert impl[1].resume_session_id is None
    assert impl[2].resume_session_id == f"impl-{r.requests.index(impl[1]) + 1}"


def test_resume_after_a_park_continues_the_session_of_the_repair_agent(tmp_path: Path) -> None:
    raw = _wf_park().model_dump(by_alias=True, exclude_unset=True)
    raw["modules"]["check"] = {"type": "exec", "cmd": "check"}
    raw["flows"]["build"] = [{"use": "check", "on_fail": {"call": "impl", "max": 2, "park": True}}]
    r = _Parking(tmp_path, WorkflowSpec.model_validate(raw), [], failing={1})
    for _ in range(2):
        engine = _parking_engine(r)
        asyncio.run(engine.run(only_task="TASK-41"))
    second = r.impl()[1]
    assert second.resume_session_id == "impl-1"
    assert second.prompt.startswith("FOLLOW")
