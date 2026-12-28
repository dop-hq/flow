"""Watches the log of a running agent or exec step and reports a silence: nothing written for
longer than the limit. A report changes nothing about the step.

The log's modification time is the time of the last write, so a reader of the run directory sees
the same as the watcher. The output of an `exec` command reaches its log only when the command
ends; until then `heard_output` moves the log's modification time."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Protocol

DEFAULT_SILENT_STEP_AFTER_MIN = 20
_CHECK_EVERY_S = 30.0
"""How often a watched log is looked at, at the latest."""

log = logging.getLogger(__name__)

_LISTENING: ContextVar[Path | None] = ContextVar("dopflow_listening_log", default=None)


class SilenceClock(Protocol):
    def now(self) -> float:
        """Epoch seconds, comparable with a file's modification time."""
        ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@contextlib.contextmanager
def listening(log_path: Path) -> Iterator[None]:
    """Within this block, `heard_output` marks `log_path` as written."""
    token = _LISTENING.set(log_path)
    try:
        yield
    finally:
        _LISTENING.reset(token)


def heard_output() -> None:
    """The running command wrote output that its log does not hold yet."""
    if (path := _LISTENING.get()) is not None:
        with contextlib.suppress(OSError):
            os.utime(path)


class SilenceWatch:
    """One silence report per silence of one log: `report(last_write)` when nothing was written for
    longer than `after_s` since `last_write`, the later of the watch's start and the log's
    modification time. The next write arms the report again."""

    def __init__(
        self, log_path: Path, *, after_s: float, clock: SilenceClock, report: Callable[[float], None]
    ) -> None:
        self.log_path = log_path
        self.after_s = after_s
        self.clock = clock
        self.report = report
        self._since = clock.now()
        self._reported: float | None = None

    def last_write(self) -> float:
        try:
            return max(self._since, self.log_path.stat().st_mtime)
        except OSError:  # not written yet
            return self._since

    def check(self) -> float:
        """Report a silence that is due; returns the seconds until the next check."""
        last = self.last_write()
        left = last + self.after_s - self.clock.now()
        if last == self._reported:
            return _CHECK_EVERY_S
        if left >= 0:
            # just past the limit: a silence is longer than it, not as long
            return min(_CHECK_EVERY_S, left + 0.001)
        self._reported = last
        self.report(last)
        return _CHECK_EVERY_S

    async def run(self) -> None:
        while True:
            try:
                delay = self.check()
            except Exception:  # a report must not fail the step
                log.warning("could not report the silence of %s", self.log_path, exc_info=True)
                delay = _CHECK_EVERY_S
            await self.clock.sleep(delay)


@contextlib.asynccontextmanager
async def watching(
    log_path: Path, *, after_s: float, clock: SilenceClock, report: Callable[[float], None]
) -> AsyncIterator[None]:
    """Watch `log_path` while the block runs; with `after_s` 0 nothing is watched."""
    if after_s <= 0:
        yield
        return
    task = asyncio.create_task(SilenceWatch(log_path, after_s=after_s, clock=clock, report=report).run())
    try:
        with listening(log_path):
            yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
