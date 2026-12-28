"""A fake `RunnerAdapter` for tests of the engine, the CLI and of packages that build on dopflow."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal

from dopflow.plugin import (
    CONTRACT_VERSION,
    EventCallback,
    LogStep,
    ProcessSpawner,
    RateWindow,
    SessionRequest,
    SessionResult,
    default_process_spawner,
    ended_by_cancel,
)

Handler = Callable[[SessionRequest, EventCallback | None], Awaitable[SessionResult]]
Decoder = Callable[[str], str | None]
Reader = Callable[[Sequence[str]], list[LogStep]]
EndOrder = Literal["forward", "reverse"] | Sequence[str]

# how long a run waits for the ones ordered ahead of it before it ends out of turn, so that one
# which cannot end (it needs this one to end first) never stalls the block
_GRACE_S = 0.05  # `forward` and `reverse` of the active block
_NAMED_GRACE_S = 1.0  # a sequence of unit ids, or an order the adapter was built with

_active_end_order: ContextVar[EndOrder | None] = ContextVar("dopflow_testing_end_order", default=None)


def _rank_fn(order: EndOrder) -> Callable[[int, str], tuple[int, int]]:
    if order == "forward":
        return lambda seq, _key: (seq, 0)
    if order == "reverse":
        return lambda seq, _key: (-seq, 0)
    pos = {item: i for i, item in enumerate(order)}
    default = len(pos)
    return lambda seq, key: (pos.get(key, default), seq)


def _make_pool_wait_hook(
    order: EndOrder,
) -> Callable[[dict[asyncio.Task[Any], str], float], Awaitable[list[asyncio.Task[Any]]]]:
    rank_of = _rank_fn(order)
    grace_cap = _GRACE_S if isinstance(order, str) else _NAMED_GRACE_S

    async def wait(running: dict[asyncio.Task[Any], str], timeout: float) -> list[asyncio.Task[Any]]:
        done, pending = await asyncio.wait(running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            return []
        start_index = {job: i for i, job in enumerate(running)}

        def job_rank(job: asyncio.Task[Any]) -> tuple[int, int]:
            return rank_of(start_index[job], running[job])

        if pending:
            best_done = min(job_rank(j) for j in done)
            ahead = {j for j in pending if job_rank(j) < best_done}
            if ahead:
                more, _ = await asyncio.wait(
                    ahead, timeout=min(timeout, grace_cap), return_when=asyncio.ALL_COMPLETED
                )
                done = done | more
        return sorted(done, key=job_rank)

    return wait


@contextmanager
def pool_end_order(order: EndOrder | None) -> Iterator[None]:
    """Fix the order in which a pool's concurrent unit runs end inside the block (`"forward"`,
    `"reverse"`, or a sequence of unit ids). Coordinates `FakeRunnerAdapter` and, where the fake
    adapter does not run or several units finish in one tick, the engine's internal pool-wait hook."""
    from dopflow.engine import wave

    order_token = _active_end_order.set(order)
    hook_token = wave._pool_wait_hook.set(None if order is None else _make_pool_wait_hook(order))
    try:
        yield
    finally:
        wave._pool_wait_hook.reset(hook_token)
        _active_end_order.reset(order_token)


def fake_runner_lines(
    *,
    session_id: str = "fake-session",
    text: str = "done",
    tokens: int = 100,
    cached_tokens: int = 0,
    cost_usd: float | None = 0.01,
    model: str | None = "fake-model",
    error: str | None = None,
    limit: bool = False,
) -> list[str]:
    """The stdout of a fake runner session: one JSON object per line, the session line first and
    the result line last. Its token and cost figures are session-cumulative."""
    result: dict[str, Any] = {"type": "result", "text": text, "tokens": tokens, "cached_tokens": cached_tokens}
    if cost_usd is not None:
        result["cost_usd"] = cost_usd
    if model is not None:
        result["model"] = model
    if error is not None or limit:
        result["error"] = error or "usage limit reached"
    if limit:
        result["limit"] = True
    return [json.dumps({"type": "session", "session_id": session_id}), json.dumps(result)]


class FakeRunnerAdapter:
    """In-memory `RunnerAdapter`.

    With `handler`, `run` records the request and returns `await handler(req, on_event)`.
    Without one, it spawns `[bin, req.prompt]` through `SessionRequest.confined` and `spawner`,
    hands the withheld credentials to the spawner, writes the runner's stdout to `log_path` and
    folds it as `fake_runner_lines` writes it. `decoder` makes it a `LogDecoder`,
    `reader` a `LogReader`."""

    contract_version = CONTRACT_VERSION
    supports_subagents = False
    applies_sandbox = True
    withholds_credentials = True
    default_model = "fake-model"

    def __init__(
        self,
        name: str = "fake",
        handler: Handler | None = None,
        *,
        bin: str = "fake-runner",
        spawner: ProcessSpawner | None = None,
        usage: RateWindow | None = None,
        decoder: Decoder | None = None,
        reader: Reader | None = None,
        end_order: EndOrder | None = None,
    ) -> None:
        self.name = name
        self._handler = handler
        self.bin = bin
        self.spawner: ProcessSpawner = spawner or default_process_spawner
        self.usage = usage
        self.calls: list[SessionRequest] = []
        self._end_order = end_order
        self._seq = 0
        self._inflight: dict[int, str] = {}
        self._finished: set[str] = set()
        self._waiters: list[asyncio.Event] = []
        if decoder is not None:
            self.decode_log_line = decoder
        if reader is not None:
            self.read_log = reader

    def _notify(self) -> None:
        for ev in self._waiters:
            ev.set()

    async def _wait_turn(self, seq: int, key: str, order: EndOrder, *, explicit: bool) -> None:
        await asyncio.sleep(0)
        rank = _rank_fn(order)
        my_rank = rank(seq, key)
        if isinstance(order, str):
            preceding: tuple[str, ...] = ()
        elif key in order:
            preceding = tuple(order[: order.index(key)])
        else:
            preceding = tuple(order)
        grace = _NAMED_GRACE_S if (explicit or not isinstance(order, str)) else _GRACE_S
        deadline = asyncio.get_running_loop().time() + grace
        while any(p not in self._finished for p in preceding) or any(
            rank(s, k) < my_rank for s, k in self._inflight.items() if s != seq
        ):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            ev = asyncio.Event()
            self._waiters.append(ev)
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=remaining)
            finally:
                if ev in self._waiters:
                    self._waiters.remove(ev)

    async def _execute(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        if self._handler is not None:
            return await self._handler(req, on_event)
        log_fh = None
        if req.log_path is not None:
            req.log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = req.log_path.open("a", encoding="utf-8")

        def on_line(line: str) -> None:
            if log_fh is not None:
                log_fh.write(line + "\n")
                log_fh.flush()
            ev = _event(line)
            if on_event is not None and ev.get("type") == "session" and ev.get("session_id"):
                on_event({"type": "session", "session_id": str(ev["session_id"])})

        try:
            proc = await self.spawner(
                req.confined([self.bin, req.prompt]),
                cwd=req.cwd,
                env=dict(req.env),
                on_line=on_line,
                withhold_credentials=req.withheld_credentials,
            )
        finally:
            if log_fh is not None:
                log_fh.close()
        return _summarize(proc.lines, proc.returncode, proc.stderr, req)

    async def run(self, req: SessionRequest, *, on_event: EventCallback | None = None) -> SessionResult:
        self.calls.append(req)
        explicit = self._end_order is not None
        order = self._end_order if explicit else _active_end_order.get()
        if order is None:
            return await self._execute(req, on_event=on_event)
        seq = self._seq
        self._seq += 1
        key = req.env.get("DOP_TASK_ID") or req.cwd.name
        self._inflight[seq] = key
        self._notify()
        try:
            result = await self._execute(req, on_event=on_event)
            await self._wait_turn(seq, key, order, explicit=explicit)
            return result
        finally:
            self._inflight.pop(seq, None)
            self._finished.add(key)
            self._notify()

    def fixes_effort(self, model: str) -> bool:
        return False

    def default_effort(self, tier: str | None) -> str | None:
        return None

    def read_usage(self, bucket: str | None = None) -> RateWindow | None:
        return self.usage


def _event(line: str) -> dict[str, Any]:
    try:
        ev = json.loads(line)
    except (json.JSONDecodeError, TypeError):
        return {}
    return ev if isinstance(ev, dict) else {}


def _summarize(lines: list[str], returncode: int, stderr: str, req: SessionRequest) -> SessionResult:
    session_id: str | None = None
    result: dict[str, Any] | None = None
    for line in lines:
        ev = _event(line)
        if ev.get("type") == "session" and ev.get("session_id") and session_id is None:
            session_id = str(ev["session_id"])
        if ev.get("type") == "result":
            result = ev
    if result is None:
        end_kind = "cancelled" if ended_by_cancel(returncode) else ("error" if returncode else "connection")
        error: str | None = stderr.strip().splitlines()[-1] if stderr.strip() else f"exit {returncode}"
        return SessionResult(ok=False, session_id=session_id, end_kind=end_kind, error=error)  # type: ignore[arg-type]
    cost = result.get("cost_usd")
    error = result.get("error") or (None if returncode == 0 else f"exit {returncode}")
    if result.get("limit"):
        end_kind = "limit"
    elif error and ended_by_cancel(returncode):
        end_kind = "cancelled"
    else:
        end_kind = "error" if error else "ok"
    return SessionResult(
        ok=error is None,
        session_id=session_id,
        text=str(result.get("text") or ""),
        end_kind=end_kind,  # type: ignore[arg-type]
        tokens=max(0, int(result.get("tokens") or 0) - req.prior_tokens),
        cached_tokens=max(0, int(result.get("cached_tokens") or 0) - req.prior_cached_tokens),
        cost_usd=None if cost is None else max(0.0, float(cost) - req.prior_cost_usd),
        error=None if error is None else str(error),
        model=result.get("model"),
    )
