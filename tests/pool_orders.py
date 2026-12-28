"""The completion orders a pool test runs under: a test whose pool can run two units at once runs
forward and reversed, one marked `order_free` runs once and fails when two units run at once after
all."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from dopflow.engine import wave
from dopflow.testing import FakeRunnerAdapter, pool_end_order

ORDERS = ("forward", "reverse")


@contextmanager
def one_unit_at_a_time() -> Iterator[None]:
    """Run the block with unit runs ending forward, and fail it on leaving when a pool, or the
    sessions of a `FakeRunnerAdapter`, had two units in flight at once."""
    overlaps: list[list[str]] = []
    sessions: Counter[str] = Counter()
    execute = FakeRunnerAdapter._execute

    async def watched_session(self: FakeRunnerAdapter, req: Any, **kwargs: Any) -> Any:
        task = req.env.get("DOP_TASK_ID") or req.cwd.name
        sessions[task] += 1
        if len(+sessions) > 1:
            overlaps.append(sorted(+sessions))
        try:
            return await execute(self, req, **kwargs)
        finally:
            sessions[task] -= 1

    with pytest.MonkeyPatch.context() as patch, pool_end_order("forward"):
        patch.setattr(FakeRunnerAdapter, "_execute", watched_session)
        wait = wave._pool_wait_hook.get()
        assert wait is not None

        async def watched_wait(running: Any, timeout: float) -> Any:
            # the pool waits for every set of units it has in flight before it takes one back
            if len(running) > 1:
                overlaps.append(sorted(running.values()))
            return await wait(running, timeout)

        token = wave._pool_wait_hook.set(watched_wait)
        try:
            yield
        finally:
            wave._pool_wait_hook.reset(token)
    if overlaps:
        pytest.fail(
            f"marked `order_free`, and {' and '.join(overlaps[0])} ran at once: remove the mark, so "
            "the test runs forward and reversed",
            pytrace=False,
        )
