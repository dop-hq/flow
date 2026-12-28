"""Processes dopflow starts and signals.

Each node process runs in a session of its own, so a Ctrl-C in dopflow's terminal reaches dopflow
and not the running runners and commands; dopflow ends each one with its children. A wave or
scheduler records its `process_identity` in `scheduler.json`, so `dop stop --now` never signals a
process that took over its pid after a crash."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any


def _signal_group(proc: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    # the leader of its own session leads a process group with its pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


DRAIN_S = 1.0
"""How long output is still read after a process group was ended: only a process that left the group
can hold a pipe open by then."""


async def _wait_for_exit(proc: asyncio.subprocess.Process) -> None:
    # not `proc.wait()`: on Python 3.12 it also waits until every holder of the pipes has closed them
    while proc.returncode is None:
        await asyncio.sleep(0.02)


async def end_process_group(proc: asyncio.subprocess.Process, *, grace_s: float = 10) -> None:
    """End `proc`, started with `start_new_session=True`, and its children: SIGTERM, then SIGKILL
    for what still runs when `proc` ended, `grace_s` passed or the wait itself was cancelled."""
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(_wait_for_exit(proc), timeout=grace_s)
    except TimeoutError:
        pass
    finally:
        _signal_group(proc, signal.SIGKILL)


async def start_group(
    start: Coroutine[Any, Any, asyncio.subprocess.Process],
) -> asyncio.subprocess.Process:
    """Await `start`, which starts a process with `start_new_session=True`.

    The process runs before `start` returns, while its pipes are still being connected, so a cancel
    that arrives then waits for the handle, ends the whole process group and is raised after it."""
    starting = asyncio.ensure_future(start)
    try:
        return await asyncio.shield(starting)
    except asyncio.CancelledError:
        while not starting.done():  # a further cancel must not lose the handle either
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([starting])
        if not starting.cancelled() and starting.exception() is None:
            proc = starting.result()
            try:
                await end_process_group(proc)
            finally:
                _close_pipes(proc)
        raise


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    # asyncio offers no public way to close the pipes of a process
    proc._transport.close()  # type: ignore[attr-defined]


async def read_until_exit(proc: asyncio.subprocess.Process, *readers: Coroutine[Any, Any, None]) -> None:
    """Run `readers` of the pipes of `proc`, started with `start_new_session=True`, until it exits,
    then end what is left of its process group and read what the pipes still hold.

    A reader that raises, or a cancel, ends the process group at once. A reader still waiting
    `DRAIN_S` after the group ended is cancelled and the pipes are closed, so a reader keeps what it
    read as it goes."""
    tasks = [asyncio.ensure_future(reader) for reader in readers]
    exited = asyncio.ensure_future(_wait_for_exit(proc))
    try:
        pending: set[asyncio.Future[None]] = {exited, *tasks}
        while exited in pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for future in done:
                future.result()
        await end_process_group(proc)
        done, _ = await asyncio.wait(tasks, timeout=DRAIN_S)
        for future in done:
            future.result()
    except BaseException:
        await end_process_group(proc)
        raise
    finally:
        for future in (exited, *tasks):
            future.cancel()
        await asyncio.gather(exited, *tasks, return_exceptions=True)
        _close_pipes(proc)


async def read_into(
    stream: asyncio.StreamReader, buffer: bytearray, *, heard: Callable[[], None] | None = None
) -> None:
    """Append everything `stream` delivers to `buffer`; `heard` is called for each chunk."""
    while chunk := await stream.read(65536):
        buffer += chunk
        if heard is not None:
            heard()


def process_identity(pid: int) -> str | None:
    """What tells the process `pid` from a later one with the same pid: the boot id and its kernel
    start time. None without `/proc` or such a process."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # field 22; the command name before it is in parentheses and may hold spaces
    return f"{boot}:{stat.rpartition(')')[2].split()[19]}"


def _is_dop(pid: int) -> bool:
    """Whether the command line of `pid` runs dopflow."""
    proc = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False)
    words = proc.stdout.split()[:4]
    return any(Path(w).name in ("dop", "dopflow") for w in words)


def terminate_dop(pid: int, identity: str | None) -> None:
    """Send SIGTERM to the dopflow process `pid`; ValueError when that pid is another process now.
    `identity` is the `process_identity` it recorded; without one its command line must name dopflow."""
    # a pidfd opened before the check keeps naming the checked process
    fd = os.pidfd_open(pid) if hasattr(os, "pidfd_open") else None
    try:
        if not (process_identity(pid) == identity if identity else _is_dop(pid)):
            raise ValueError(f"pid {pid} is not the recorded wave or scheduler any more; it ended without a trace")
        if fd is not None:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    finally:
        if fd is not None:
            os.close(fd)
