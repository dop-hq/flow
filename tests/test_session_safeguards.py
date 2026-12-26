"""What an agent node holds on to around a session: board writes across a limit or a lost session,
the fresh session's counters, the account's quota window, live events and refused settings."""

from __future__ import annotations

import asyncio
from pathlib import Path

from test_limit_retry import T0, Clock, _engine, _events, _limited

from dopflow.board import CommentRequest, CreateRequest, send_board_request
from dopflow.journal import NodeFailedEvent, ToolDeniedEvent
from dopflow.protocols import (
    EventCallback,
    RateWindow,
    SessionRequest,
    SessionResult,
    TaskSpec,
    TokenUsage,
)
from dopflow.testing import FakeTaskProvider


def _board() -> FakeTaskProvider:
    return FakeTaskProvider([{"id": "TASK-1", "title": "Do it", "status": "ready"}])


def _write(req: SessionRequest) -> None:
    """A comment and a new task, as a session writes them through `dop board`."""
    send_board_request(req.env["DOP_SOCKET"], CommentRequest(body="progress"))
    send_board_request(req.env["DOP_SOCKET"], CreateRequest(spec=TaskSpec(title="Follow-up")))


def _assert_written_once(board: FakeTaskProvider) -> None:
    assert [body for _, body in board.comments if body == "progress"] == ["progress"]
    assert [c.task.title for c in board.created] == ["Follow-up"]


def test_the_session_after_an_account_limit_repeats_no_board_write(tmp_path: Path) -> None:
    board = _board()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        _write(req)
        if req.resume_session_id is None:
            return _limited("sess-1", reset_in=300)
        return SessionResult(ok=True, session_id="sess-1", text="done")

    engine, reqs = _engine(tmp_path, Clock(), handler, tasks=board)  # type: ignore[arg-type]
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok, outcome.error
    assert len(reqs) == 2
    _assert_written_once(board)


def test_the_fresh_session_for_a_lost_one_repeats_no_board_write_and_counts_from_zero(tmp_path: Path) -> None:
    board = _board()

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        _write(req)  # the resumed session replays the writes, so the fresh one needs them loaded again
        if len(reqs) == 1:
            return _limited("sess-1", reset_in=300).model_copy(
                update={"cached_tokens": 10, "cost_usd": 0.5, "usage": TokenUsage(input=50)}
            )
        if req.resume_session_id is not None:
            return SessionResult(ok=False, end_kind="error", resume_failed=True)
        return SessionResult(ok=True, session_id="sess-2", text="done")

    engine, reqs = _engine(tmp_path, Clock(), handler, tasks=board)  # type: ignore[arg-type]
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok, outcome.error
    _, resumed, fresh = reqs
    assert (resumed.prior_tokens, resumed.prior_cached_tokens, resumed.prior_cost_usd) == (50, 10, 0.5)
    assert resumed.prior_usage == TokenUsage(input=50)
    assert fresh.resume_session_id is None
    assert (fresh.prior_tokens, fresh.prior_cached_tokens, fresh.prior_cost_usd, fresh.prior_usage) == (0, 0, 0.0, None)
    _assert_written_once(board)


def test_the_quota_a_session_reports_at_its_end_reaches_the_router(tmp_path: Path) -> None:
    window = RateWindow(status="allowed", five_hour_util=0.5, five_hour_resets_at=int(T0) + 600)

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="sess-1", text="done", rate=window)

    engine, _ = _engine(tmp_path, Clock(), handler)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok, outcome.error
    assert engine.router is not None
    assert engine.router.rate_of("acct-a", probe=False) == window


def test_a_limit_without_a_window_blocks_the_account(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        if len(reqs) == 1:
            return SessionResult(ok=False, session_id="sess-a", end_kind="limit", error="usage limit reached")
        return SessionResult(ok=True, session_id="sess-b", text="done")

    engine, reqs = _engine(tmp_path, Clock(), handler, wait_for_reset_up_to_min=1)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok, outcome.error
    starts = [e for e in _events(outcome) if e.event == "node_started"]
    assert [(s.account, s.switch_mode) for s in starts] == [("acct-a", None), ("acct-b", "takeover")]
    assert engine.router is not None
    assert engine.router.block_of("acct-a")[0] is True


def test_the_denials_and_the_quota_a_session_reports_while_it_runs_are_kept(tmp_path: Path) -> None:
    window = RateWindow(status="allowed", five_hour_util=0.25, five_hour_resets_at=int(T0) + 600)

    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        assert on_event is not None
        on_event({"type": "denied", "tool": "Bash", "reason": "outside the lane"})
        on_event({"type": "rate", "rate": window.model_dump()})
        return SessionResult(ok=True, session_id="sess-1", text="done")

    engine, _ = _engine(tmp_path, Clock(), handler)
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert outcome.ok, outcome.error
    (denied,) = [e for e in _events(outcome) if isinstance(e, ToolDeniedEvent)]
    assert (denied.node_id, denied.task_id, denied.tool, denied.reason) == (
        "build/impl", "TASK-1", "Bash", "outside the lane",
    )
    assert engine.router is not None
    assert engine.router.rate_of("acct-a", probe=False) == window


def test_an_account_with_hooks_is_refused_on_a_harness_that_merges_no_settings(tmp_path: Path) -> None:
    async def handler(req: SessionRequest, on_event: EventCallback | None) -> SessionResult:
        return SessionResult(ok=True, session_id="sess-1", text="done")

    engine, reqs = _engine(tmp_path, Clock(), handler)
    assert engine.router is not None
    account = engine.router.spec.accounts["acct-a"]
    assert not account.settings
    account.hooks["Stop"] = [{"hooks": [{"type": "command", "command": "true"}]}]
    outcome = asyncio.run(engine.run(only_task="TASK-1"))

    assert not outcome.ok
    assert reqs == []
    failed = [e for e in _events(outcome) if isinstance(e, NodeFailedEvent)]
    assert failed and all("merges no settings" in e.error for e in failed)
