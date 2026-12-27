"""Waits of tests: each waits for a state with an upper bound that fails, never for a fixed time.

A test that runs the engine waits for the event in a run journal that shows the state; a fake that
must act after something else waits for that event too."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from dopflow.journal import EventJournal

BOUND_S = 60.0
"""How long a test waits for a state before it fails; far beyond what a loaded machine takes."""


async def until(reached: Callable[[], object], what: str, *, timeout: float = BOUND_S) -> None:
    """Return once `reached()` is true; fail, naming `what`, after `timeout`."""
    end = time.monotonic() + timeout
    while not reached():
        assert time.monotonic() < end, f"timed out after {timeout}s waiting for {what}"
        await asyncio.sleep(0.01)


def journaled(runs_dir: Path, kind: type, **fields: Any) -> bool:
    """Whether a journal under `runs_dir` holds an event of `kind` with these field values."""
    return any(
        isinstance(event, kind) and all(getattr(event, name) == value for name, value in fields.items())
        for path in sorted(runs_dir.glob("*/events.jsonl"))
        for event in EventJournal(path.parent).read_events()
    )


async def cancel_when(job: Coroutine[Any, Any, Any], reached: Callable[[], object], what: str) -> None:
    """Run `job` until `reached()` is true, then cancel it, as a signal does; fail when `job` ends
    by itself or the state is not reached in time."""
    task = asyncio.ensure_future(job)
    try:
        await until(lambda: task.done() or reached(), what)
        assert not task.done(), f"ended before {what}: {task.result()}"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def queued(lock: asyncio.Lock | asyncio.Semaphore) -> int:
    """How many tasks wait to acquire `lock`. A test reads this where it needs the waiter
    queued, not only journaled."""
    turn = getattr(lock, "_turn", None)  # where the waiters of a shared `TrackedLock` line up
    return len(getattr(lock, "_waiters", None) or ()) + (queued(turn) if turn is not None else 0)


class BoardReads:
    """Counts the reads of a task provider's board, to see that a running pool looked at it again
    where it journals nothing about what it read."""

    def __init__(self, provider: Any) -> None:
        self.count = 0
        read = provider.list_tasks

        def counting(*args: Any, **kwargs: Any) -> Any:
            self.count += 1
            return read(*args, **kwargs)

        provider.list_tasks = counting

    async def more(self, reads: int = 2) -> None:
        """Return once the board was read `reads` more times."""
        target = self.count + reads
        await until(lambda: self.count >= target, f"{reads} more reads of the board")
