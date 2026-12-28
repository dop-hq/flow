"""`session` of a module decides whether a node that runs again continues its session; `session` on
the edge that sent it back wins."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from test_limit_retry import Clock
from test_resume_prompt import FOLLOW, FULL, _Run, _two_accounts, _wf

from dopflow.engine import ExecResult, StepEngine
from dopflow.journal import (
    EventJournal,
    JournalEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
)
from dopflow.protocols import EventCallback, RateWindow, SessionRequest, SessionResult
from dopflow.routing import PolicyRouter
from dopflow.schema import WorkflowSpec


def _wf_sessions(module: str | None, edge: str | None) -> WorkflowSpec:
    wf = _wf()
    impl = wf.modules["impl"]
    impl.session = module or "fresh"  # type: ignore[assignment]
    review = wf.flows["build"][1]  # type: ignore[index]
    assert review.on_findings is not None
    review.on_findings.session = edge  # type: ignore[assignment]
    return wf


def _impl(r: _Run) -> list[SessionRequest]:
    return [q for q in r.requests if not q.prompt.startswith("REVIEW")]


def test_module_resume_continues_the_session_on_an_edge_without_session(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf_sessions("resume", None), ["first round", "second round", ""])
    r.run()
    impl = _impl(r)
    assert [q.resume_session_id for q in impl] == [None, "impl-1", "impl-1"]
    assert impl[0].prompt == "FULL TASK-41 round 1"
    assert all(q.prompt.startswith("FOLLOW") for q in impl[1:])


@pytest.mark.parametrize(
    ("module", "edge", "resumed"),
    [
        ("resume", "fresh", False),
        ("fresh", "resume", True),
        ("fresh", None, False),
        (None, None, False),
    ],
)
def test_session_on_the_edge_wins_over_the_module(
    tmp_path: Path, module: str | None, edge: str | None, resumed: bool
) -> None:
    r = _Run(tmp_path, _wf_sessions(module, edge), ["first round", ""])
    r.run()
    first, second = _impl(r)
    assert first.resume_session_id is None
    assert second.resume_session_id == ("impl-1" if resumed else None)
    assert second.prompt.startswith("FOLLOW") is resumed


@pytest.mark.parametrize("mode", ["takeover", "restart"])
def test_a_session_of_another_account_is_not_resumed(tmp_path: Path, mode: str) -> None:
    clock = Clock()
    router = _two_accounts(clock)
    r = _Run(tmp_path, _wf_sessions("resume", None), ["first round", "second round", ""], sleep_fn=clock.sleep)
    original = r.handler

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("REVIEW") and len(r.rounds) == 3:  # acct-a is blocked from here on
            router.report_limit("acct-a", resets_at=int(clock.now) + 3600)
        res = await original(req, on_event)
        if len(_impl(r)) == 2 and not req.prompt.startswith("REVIEW"):
            return SessionResult(ok=True, text="done")  # the session on acct-b reports no session id
        return res

    r.handler = handler  # type: ignore[method-assign]
    engine = r.engine(router)
    engine.on_harness_switch = mode  # type: ignore[assignment]
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    # neither the takeover nor the attempt after it resumes the session of acct-a
    assert [q.resume_session_id for q in _impl(r)] == [None, None, None]
    assert not _impl(r)[2].prompt.startswith("FOLLOW")


def test_a_session_of_another_harness_is_not_resumed(tmp_path: Path) -> None:
    r = _Run(tmp_path, _wf_sessions("resume", None), ["first round", ""])
    original = r.handler
    engine = r.engine()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if req.prompt.startswith("REVIEW"):
            engine.harness_override = "agy"
        return await original(req, on_event)

    r.handler = handler  # type: ignore[method-assign]
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    assert [q.resume_session_id for q in _impl(r)] == [None, None]


def _wf_gate() -> WorkflowSpec:
    """`impl` resumes; a failing `gate` sends the flow back with `session: fresh`, a failing `impl` without."""
    return WorkflowSpec.model_validate(
        {
            "name": "gated",
            "modules": {
                "impl": {
                    "type": "agent",
                    "requires": "llm(task:standard)",
                    "session": "resume",
                    "prompt": FULL,
                    "resume_prompt": FOLLOW,
                },
                "gate": {"type": "exec", "cmd": "true"},
            },
            "flows": {
                "build": [
                    {"use": "impl", "on_fail": {"goto": "impl", "max": 1}},
                    {"use": "gate", "on_fail": {"goto": "impl", "session": "fresh", "max": 1}},
                ]
            },
        }
    )


def _gated_run(tmp_path: Path) -> tuple[_Run, StepEngine]:
    """The gate fails once, and the fresh attempt after it fails before it reports a session id."""
    r = _Run(tmp_path, _wf_gate(), [])
    gates: list[str] = []

    async def gate(cmd: str, cwd: Path, env: dict[str, str]) -> ExecResult:
        gates.append(cmd)
        return ExecResult(1 if len(gates) == 1 else 0)

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        r.requests.append(req)
        if len(r.requests) == 2:
            return SessionResult(ok=False, error="crashed early")
        return SessionResult(ok=True, session_id=req.resume_session_id or f"impl-{len(r.requests)}", text="done")

    r.handler = handler  # type: ignore[method-assign]
    engine = r.engine()
    engine.exec_runner = gate
    return r, engine


def _cut_journal(events_path: Path, after: Callable[[JournalEvent], bool]) -> None:
    """Drop every journal line after the first event `after` matches, as a killed run leaves it."""
    lines = events_path.read_text(encoding="utf-8").splitlines(keepends=True)
    events = EventJournal(events_path.parent).read_events()
    end = next(i for i, ev in enumerate(events) if after(ev))
    events_path.write_text("".join(lines[: end + 1]), encoding="utf-8")


def _sent(requests: list[SessionRequest]) -> list[tuple[str | None, str]]:
    return [(q.resume_session_id, q.prompt.split()[0]) for q in requests]


def test_a_failed_fresh_attempt_leaves_no_earlier_session_to_resume(tmp_path: Path) -> None:
    r, engine = _gated_run(tmp_path)
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    assert _sent(r.requests) == [(None, "FULL"), (None, "FULL"), (None, "FULL")]


def test_dop_resume_after_a_failed_fresh_attempt_starts_a_new_session_too(tmp_path: Path) -> None:
    r, engine = _gated_run(tmp_path)
    outcome = asyncio.run(engine.run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    _cut_journal(outcome.events_path, lambda ev: isinstance(ev, NodeFailedEvent) and ev.node_id == "build/impl")
    del r.requests[:]
    later: list[SessionRequest] = []

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        later.append(req)
        return SessionResult(ok=True, session_id=req.resume_session_id or "impl-new", text="done")

    r.handler = handler  # type: ignore[method-assign]
    resumed = asyncio.run(r.engine().run(only_task="TASK-41", run_id=outcome.run_id))
    assert resumed.ok, resumed.error
    assert resumed.resumed
    assert _sent(later) == [(None, "FULL")]


def _lost_session_then_limit(tmp_path: Path) -> tuple[_Run, PolicyRouter, Clock]:
    """The runner no longer knows the session, and the fresh one hits its limit before it names one."""
    clock = Clock()
    router = _two_accounts(clock)
    r = _Run(tmp_path, _wf_sessions("resume", None), ["first round", ""], sleep_fn=clock.sleep)
    r.fail_resume_of = {3}
    original = r.handler

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if len(r.requests) == 3:
            r.requests.append(req)
            return SessionResult(
                ok=False,
                end_kind="limit",
                error="usage limit reached",
                rate=RateWindow(status="rejected", five_hour_resets_at=int(clock.now) + 300),
            )
        return await original(req, on_event)

    r.handler = handler  # type: ignore[method-assign]
    return r, router, clock


def test_the_limit_retry_of_the_fresh_session_does_not_ask_for_the_unknown_one(tmp_path: Path) -> None:
    r, router, _ = _lost_session_then_limit(tmp_path)
    outcome = asyncio.run(r.engine(router).run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    impl = _impl(r)
    assert [q.resume_session_id for q in impl] == [None, "impl-1", None, None]
    assert not impl[3].prompt.startswith("FOLLOW")


def test_dop_resume_of_the_fresh_session_does_not_ask_for_the_unknown_one(tmp_path: Path) -> None:
    r, router, clock = _lost_session_then_limit(tmp_path)
    outcome = asyncio.run(r.engine(router).run(only_task="TASK-41"))
    assert outcome.ok, outcome.error
    _cut_journal(outcome.events_path, lambda ev: isinstance(ev, NodeWaitingEvent))
    clock.now += 4000
    again = _Run(tmp_path, r.wf, [""], sleep_fn=clock.sleep)
    resumed = asyncio.run(again.engine(_two_accounts(clock)).run(only_task="TASK-41", run_id=outcome.run_id))
    assert resumed.ok, resumed.error
    assert resumed.resumed
    first = _impl(again)[0]
    assert first.resume_session_id is None
    assert first.prompt.startswith("FULL")


@pytest.mark.parametrize(
    ("session", "sent"), [("resume", ("impl-1", "FOLLOW")), ("fresh", (None, "FULL"))], ids=["continued", "new"]
)
def test_dop_resume_of_an_attempt_killed_before_its_session_was_reported(
    tmp_path: Path, session: str, sent: tuple[str | None, str]
) -> None:
    r = _Run(tmp_path, _wf_sessions(session, None), ["first round", ""])
    outcome = r.run()
    _cut_journal(outcome.events_path, lambda ev: isinstance(ev, NodeStartedEvent) and ev.attempt == 2)
    again = _Run(tmp_path, r.wf, [""])
    resumed = asyncio.run(again.engine().run(only_task="TASK-41", run_id=outcome.run_id))
    assert resumed.ok, resumed.error
    assert resumed.resumed
    assert _sent(_impl(again))[0] == sent
