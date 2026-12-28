"""The locks an engine's runs share: named `lock:` semaphores and the landing turn per target branch.
A lock knows who holds it, so a run that has to wait can say for whom. A lock the policy lists under
`locks` also holds a slot of the machine (`dopflow.slots`), so its count covers every dop process."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable

from dopflow import slots
from dopflow.journal import LockHolder


class Hold:
    """One holder's place in a `TrackedLock`."""

    def __init__(self, lock: TrackedLock, holder: LockHolder, slot: slots.Slot | None = None) -> None:
        self._lock = lock
        self.holder = holder
        self.slot = slot

    def at(self, node_id: str) -> None:
        """The holder is at node `node_id` now; the runs waiting for the lock hear of it."""
        if self.holder.node_id != node_id:
            self.holder = self.holder.model_copy(update={"node_id": node_id})
            self._lock._changed()


class TrackedLock(asyncio.Semaphore):
    """A semaphore of `count` that names its holders to the ones that wait. With `shared`, the
    machine's slots and the lock's name in them, `count` covers the holders of every process."""

    def __init__(self, count: int = 1, *, shared: tuple[slots.MachineSlots, str] | None = None) -> None:
        super().__init__(count)
        self._count = count
        self._shared = shared
        self._turn = asyncio.Lock()  # waiters take a slot of the machine in the order they came
        self._full = False  # the last try found no free slot of the machine
        self._holds: list[Hold] = []
        self._watchers: list[Callable[[], None]] = []

    def _changed(self) -> None:
        for tell in list(self._watchers):
            # a waiter whose journal fails must not fail the run that holds the lock
            with contextlib.suppress(Exception):
                tell()

    def _holders(self) -> list[LockHolder]:
        holders = [h.holder for h in self._holds]
        if self._shared is not None:
            machine, name = self._shared
            own = frozenset(h.slot.path for h in self._holds if h.slot is not None and h.slot.path is not None)
            holders += machine.holders("lock", name, but=own)
        return holders

    async def _admit(self, holder: LockHolder) -> slots.Slot | None:
        """Take one place of the lock, and the machine's slot of a shared one."""
        async with self._turn if self._shared is not None else contextlib.nullcontext():
            await self.acquire()
            try:
                while self._shared is not None:
                    machine, name = self._shared
                    slot = machine.take("lock", name, self._count, holder)
                    self._full = slot is None
                    if slot is not None:
                        return slot
                    self._changed()  # the waiters hear who holds the lock now
                    await asyncio.sleep(slots.POLL_S)
            except BaseException:
                self.release()
                raise
        return None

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
            holders = self._holders()
            # none: the lock is passing to the next waiter, which is told of when it has it; unless
            # another process holds it and names no run
            if (holders or self._full) and holders != told:
                waiting(holders)
                told = holders

        self._watchers.append(tell)
        try:
            if self.locked() or self._turn.locked():
                tell()
            slot = await self._admit(holder)
        finally:
            self._watchers.remove(tell)
        held = Hold(self, holder, slot)
        self._holds.append(held)
        try:
            self._changed()
            if told is not None:
                acquired()
            yield held
        finally:
            self._holds.remove(held)
            if slot is not None:
                slot.release()
            self.release()
