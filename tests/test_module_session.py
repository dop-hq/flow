"""`session` of a module decides whether a node that runs again continues its session; `session` on
the edge that sent it back wins."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from test_limit_retry import Clock
from test_resume_prompt import _Run, _two_accounts, _wf

from dopflow.protocols import EventCallback, SessionRequest, SessionResult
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
