"""The locks an engine's runs share: named `lock:` semaphores and the landing turn per target branch.
A lock knows who holds it, so a run that has to wait can say for whom."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

from dopflow.journal import LockHolder


class Hold:
    """One holder's place in a `TrackedLock`."""

    def __init__(self, lock: TrackedLock, holder: LockHolder) -> None:
        self._lock = lock
        self.holder = holder

    def at(self, node_id: str) -> None:
        """The holder is at node `node_id` now; the runs waiting for the lock hear of it."""
        if self.holder.node_id != node_id:
            self.holder = self.holder.model_copy(update={"node_id": node_id})
            self._lock._changed()


class TrackedLock(asyncio.Semaphore):
    """A semaphore of `count` that names its holders to the ones that wait."""

    def __init__(self, count: int = 1) -> None:
        super().__init__(count)
        self._holds: list[Hold] = []
        self._watchers: list[Callable[[], None]] = []

    def _changed(self) -> None:
        for tell in list(self._watchers):
            # a waiter whose journal fails must not fail the run that holds the lock
            with contextlib.suppress(Exception):
                tell()

    @contextlib.asynccontextmanager
    async def hold(
        self,
        holder: LockHolder,
        *,
        waiting: Callable[[list[LockHolder]], None],
        acquired: Callable[[], None],
    ) -> AsyncIterator[Hold]:
        """Hold the lock. Only when it is not free at once, `waiting` gets the holders, again each
        time they change, and `acquired` is called once the wait is over."""
        told: list[LockHolder] | None = None

        def tell() -> None:
            nonlocal told
            holders = [h.holder for h in self._holds]
            # none: the lock is passing to the next waiter, which is told of when it has it
            if holders and holders != told:
                waiting(holders)
                told = holders

        watching = self.locked()
        if watching:
            self._watchers.append(tell)
        try:
            if watching:
                tell()
            await self.acquire()
        finally:
            if watching:
                self._watchers.remove(tell)
        held = Hold(self, holder)
        self._holds.append(held)
        try:
            self._changed()
            if told is not None:
                acquired()
            yield held
        finally:
            self._holds.remove(held)
            self.release()
