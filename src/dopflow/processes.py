"""Processes dopflow starts and signals.

Each node process runs in a session of its own, so a Ctrl-C in dopflow's terminal reaches dopflow
and not the running runners and commands; dopflow ends a cancelled one with its children. A wave or
scheduler records its `process_identity` in `scheduler.json`, so `dop stop --now` never signals a
process that took over its pid after a crash."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from pathlib import Path


def _signal_group(proc: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    # the leader of its own session leads a process group with its pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


async def end_process_group(proc: asyncio.subprocess.Process, *, grace_s: float = 10) -> None:
    """End `proc`, started with `start_new_session=True`, and its children: SIGTERM, then SIGKILL
    for what still runs when `proc` ended, `grace_s` passed or the wait itself was cancelled."""
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_s)
    except TimeoutError:
        pass
    finally:
        _signal_group(proc, signal.SIGKILL)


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
