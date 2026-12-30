"""Processes dopflow starts and signals.

Each runner and captured command runs in a session of its own, so a Ctrl-C in dopflow's terminal
reaches dopflow and not them; dopflow ends each one with its children. An interactive command needs
the terminal and stays in dopflow's process group, so a Ctrl-C reaches it as well, and dopflow
signals the processes of its tree one by one and never that group. A wave or
scheduler records its `process_identity` in `scheduler.json`, so `dop stop --now` never signals a
process that took over its pid after a crash."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import subprocess
from collections.abc import Callable, Coroutine, Iterable
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_PROC = Path("/proc")


def _signal_group(proc: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    # the leader of its own session leads a process group with its pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


GRACE_S = 10.0
"""How long a process dopflow ends has between SIGTERM and SIGKILL, and how long an interactive
command that got a Ctrl-C has to end before SIGTERM."""

KILL_WAIT_S = 1.0
"""How long a killed process is awaited; one that still runs then is one dopflow cannot end."""

DRAIN_S = 1.0
"""How long output is still read after a process group was ended: only a process that left the group
can hold a pipe open by then."""

cancelled_by: set[signal.Signals] = set()
"""The signals that have cancelled what runs. A Ctrl-C (SIGINT) reaches an interactive command too;
SIGTERM and SIGHUP end it at once."""


async def _wait_for_exit(proc: asyncio.subprocess.Process) -> None:
    # not `proc.wait()`: on Python 3.12 it also waits until every holder of the pipes has closed them
    while proc.returncode is None:
        await asyncio.sleep(0.02)


async def end_process_group(proc: asyncio.subprocess.Process, *, grace_s: float = GRACE_S) -> None:
    """End `proc`, started with `start_new_session=True`, and its children: SIGTERM, then SIGKILL
    for what still runs when `proc` ended, `grace_s` passed or the wait itself was cancelled."""
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(_wait_for_exit(proc), timeout=grace_s)
    except TimeoutError:
        pass
    finally:
        _signal_group(proc, signal.SIGKILL)


def _process_table(pids: Iterable[int] | None = None) -> dict[int, tuple[int, bool, str]]:
    """`(parent pid, whether it runs, start time)` by pid, of `pids` or of every process. Where there
    is no `/proc`, `ps` lists every process and no start time."""
    if not (_PROC / "self/stat").exists():
        ps = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,state="], capture_output=True, text=True, check=False)
        rows = (line.split() for line in ps.stdout.splitlines())
        return {int(row[0]): (int(row[1]), not row[2].startswith("Z"), "") for row in rows}
    if pids is None:
        pids = [int(name) for name in os.listdir(_PROC) if name.isdigit()]
    table = {}
    for pid in pids:
        try:
            stat = (_PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fields = stat.rpartition(")")[2].split()  # the command name before it may hold spaces
        # a zombie with further threads is a process of which only the main thread has exited
        table[pid] = (int(fields[1]), fields[0] != "Z" or int(fields[17]) > 1, fields[19])
    return table


def _running(members: dict[int, str]) -> dict[int, str]:
    """The processes of `members`, start time by pid, that still run; a later process with the pid of
    one has another start time."""
    table = _process_table(members)
    return {pid: start for pid, start in members.items() if pid in table and table[pid][1:] == (True, start)}


def _children(tree: dict[int, str], table: dict[int, tuple[int, bool, str]]) -> dict[int, str]:
    """The running processes of `table` that have their parent in `tree` and are not in it."""
    return {
        pid: start for pid, (parent, running, start) in table.items() if running and parent in tree and pid not in tree
    }


def _root(proc: asyncio.subprocess.Process) -> dict[int, str]:
    """`proc` by pid with its start time; empty when it has exited."""
    # an exited `proc` has no tree, and its pid may name another process by now
    table = _process_table([proc.pid]) if proc.returncode is None else {}
    return {pid: start for pid, (_, _, start) in table.items() if pid == proc.pid}


def _tree(proc: asyncio.subprocess.Process) -> tuple[dict[int, str], dict[int, int]]:
    """`proc` and every process running below it (start time by pid), and each descendant's parent
    pid within that tree."""
    tree = _running(_root(proc))
    table = _process_table() if tree else {}
    parent_of: dict[int, int] = {}
    while found := _children(tree, table):
        for pid in found:
            parent_of[pid] = table[pid][0]
        tree.update(found)
    return tree, parent_of


def _send(pids: Iterable[int], sig: signal.Signals) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


def _signal_tree(members: dict[int, str], sig: signal.Signals) -> dict[int, str]:
    """Send `sig` to the running processes of `members` and to all running below them, and return
    those. Each is stopped while the tree is listed, so none starts a process unseen."""
    tree = _running(members)
    found = dict(tree)
    try:
        for _ in range(100):  # one that dopflow cannot stop may go on starting processes
            if not found:
                break
            _send(found, signal.SIGSTOP)
            found = _children(tree, _process_table())
            tree.update(found)
        _send(tree, sig)
    finally:
        _send(tree, signal.SIGCONT)
    return tree


async def _wait_for_tree(
    proc: asyncio.subprocess.Process, members: dict[int, str], *, while_: Callable[[], bool] = lambda: True
) -> None:
    """Wait until `proc` and the processes of `members` have exited, or `while_` is false."""
    while while_() and (proc.returncode is None or _running(members)):
        await asyncio.sleep(0.05)


async def end_process(
    proc: asyncio.subprocess.Process, *, grace_s: float | None = None, members: dict[int, str] | None = None
) -> None:
    """End `proc`, which shares dopflow's process group, with every process running below it, and
    with `members` (start time by pid) and what runs below those, and no other: SIGTERM, then SIGKILL
    for what still runs when `grace_s` (default `GRACE_S`) passed or the wait itself was cancelled.
    Returns once they have exited; one that dopflow cannot end is named in a warning. A process whose
    parent has exited is no longer below `proc` and runs on, unless `members` holds it."""
    members = _signal_tree({**(members or {}), **_root(proc)}, signal.SIGTERM)
    try:
        await asyncio.wait_for(_wait_for_tree(proc, members), timeout=GRACE_S if grace_s is None else grace_s)
    except TimeoutError:
        pass
    finally:
        members = _signal_tree(members, signal.SIGKILL)
        try:
            await asyncio.wait_for(_wait_for_tree(proc, members), timeout=KILL_WAIT_S)
        except TimeoutError:
            for pid in _running(members):
                log.warning("could not end process %d of an interactive command; it keeps running", pid)


def _got_ctrl_c() -> bool:
    return cancelled_by == {signal.SIGINT}


_SHELLS = frozenset(
    {
        "sh",
        "bash",
        "dash",
        "ash",
        "zsh",
        "ksh",
        "mksh",
        "lksh",
        "pdksh",
        "oksh",
        "yash",
        "csh",
        "tcsh",
        "fish",
        "busybox",
    }
)


def _read_signal_mask(status_path: Path, field: str) -> int | None:
    """The signal bitmask `field` (such as `SigIgn`) in `status_path`; None when unreadable."""
    try:
        status = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    prefix = f"{field}:"
    return next((int(line.split()[1], 16) for line in status.splitlines() if line.startswith(prefix)), None)


def _ignores_ctrl_c(pid: int) -> bool | None:
    """Whether `pid` ignores SIGINT and SIGQUIT; None where `/proc` cannot tell."""
    mask = _read_signal_mask(_PROC / str(pid) / "status", "SigIgn")
    if mask is None:
        return None
    # both: a clean-up that guards itself against a further Ctrl-C ignores SIGINT alone
    both = 1 << (signal.SIGINT - 1) | 1 << (signal.SIGQUIT - 1)
    return mask & both == both


def _blocks_sigchld(pid: int) -> bool:
    """Whether any thread of `pid` blocks SIGCHLD, as `system()` does on its calling thread."""
    sigchld = 1 << (signal.SIGCHLD - 1)
    task_dir = _PROC / str(pid) / "task"
    try:
        status_files = [task_dir / tid / "status" for tid in os.listdir(task_dir)]
    except OSError:
        status_files = []
    if not status_files:
        status_files = [_PROC / str(pid) / "status"]
    for path in status_files:
        mask = _read_signal_mask(path, "SigBlk")
        if mask is not None and bool(mask & sigchld):
            return True
    return False


def _is_shell(pid: int) -> bool:
    """Whether `/proc` names a shell as the executable of `pid`."""
    try:
        exe = os.readlink(_PROC / str(pid) / "exe")
    except OSError:
        return False
    name = Path(exe.removesuffix(" (deleted)")).name.lstrip(".")
    for suffix in ("-wrapped", "-static"):
        name = name.removesuffix(suffix)
    return name in _SHELLS or name.startswith("ksh93")


def _open_file(pid: int, fd: int) -> str:
    """What `/proc` says `fd` of `pid` is, such as `/dev/null` or `pipe:[7]`; empty when it is closed
    or cannot be read."""
    try:
        return os.readlink(_PROC / str(pid) / "fd" / str(fd))
    except OSError:
        return ""


def _open_files(pid: int) -> set[str]:
    """Every open file target `/proc` reports for `pid`; empty when it cannot be read."""
    fd_dir = _PROC / str(pid) / "fd"
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return set()
    targets: set[str] = set()
    for entry in entries:
        with contextlib.suppress(OSError):
            targets.add(os.readlink(fd_dir / entry))
    return targets


def _background_jobs(members: dict[int, str], parent_of: dict[int, int]) -> set[int]:
    """The processes of `members` that a shell without job control runs as `&` jobs: they ignore
    SIGINT and SIGQUIT and read from no terminal, write into a pipeline pipe a sibling job reads
    (bash leaves the terminal to the first process of a pipeline), or run below one of those with
    both signals still ignored. `system()` ignores both too and blocks SIGCHLD: a non-shell that
    blocks SIGCHLD on any thread and has a child that does not ignore both is no job. Empty where
    `/proc` cannot tell."""
    stdin = {pid: _open_file(pid, 0) for pid in members if _ignores_ctrl_c(pid)}
    if not stdin:
        return set()
    # `system()` blocks SIGCHLD on its calling thread and gives its child the signals as they were;
    # a shell waiting for a job's program that installed its own SIGINT handler blocks SIGCHLD too
    # (bash), so shells stay. Listed anew, since `system()` may have spawned its child after `members`
    # were listed, and removed before `jobs` and `pipes` so neither adds a `system()` caller back.
    system_callers = {pid for pid in stdin if _blocks_sigchld(pid) and not _is_shell(pid)}
    if system_callers:
        for caller in {
            parent
            for pid, (parent, _, _) in _process_table().items()
            if parent in system_callers and _ignores_ctrl_c(pid) is False
        }:
            stdin.pop(caller, None)
    jobs = {pid for pid, file in stdin.items() if not file.startswith(("/dev/pts/", "/dev/tty"))}
    # a bash `&` pipeline gives its stages the same parent, which closes both ends of the pipe
    # (unlike `exec > >(tee log)` or `exec 3> >(tee log)`, where the parent still holds the pipe)
    pipe_jobs = [
        (parent, pipe)
        for pid in jobs
        if (parent := parent_of.get(pid)) is not None and (pipe := stdin[pid]).startswith("pipe:")
    ]
    parent_fds = {parent: _open_files(parent) for parent, _ in pipe_jobs}
    pipes = {(parent, pipe) for parent, pipe in pipe_jobs if pipe not in parent_fds[parent]}
    jobs |= {
        pid
        for pid in stdin
        if (parent := parent_of.get(pid)) is not None
        and ((parent, _open_file(pid, 1)) in pipes or (parent, _open_file(pid, 2)) in pipes)
    }
    # a compound first element of a bash `&` pipeline may redirect its children's stdout too
    while added := {pid for pid in stdin if pid not in jobs and parent_of.get(pid) in jobs}:
        jobs |= added
    return jobs


async def _end_cancelled(proc: asyncio.subprocess.Process) -> None:
    """End `proc`, which shares dopflow's process group, after a cancel (`end_process`). When only a
    Ctrl-C cancels, the command got it too: it and what runs below it have `GRACE_S` to end by
    themselves first. SIGTERM or SIGHUP, or a further cancel of this wait, ends that time, and so
    does the exit of `proc` when only background jobs are left."""
    # listed before the wait: a process stays one of these after its parent has exited
    members, parent_of = _tree(proc)
    # decided here, once: a clean-up may ignore the signals later
    jobs = _background_jobs(members, parent_of)

    def ends_by_itself() -> bool:
        # the jobs ignore the Ctrl-C, and with `proc` gone nothing is left to end them
        return _got_ctrl_c() and (proc.returncode is None or bool(_running(members).keys() - jobs))

    try:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_wait_for_tree(proc, members, while_=ends_by_itself), timeout=GRACE_S)
    finally:
        await end_process(proc, members=members)


async def wait_or_end(proc: asyncio.subprocess.Process) -> None:
    """Wait until `proc`, which shares dopflow's process group and has no pipes, exits; a cancel
    ends it and what runs below it, after a Ctrl-C only what has not ended by itself within
    `GRACE_S`, and is raised after that."""
    try:
        await proc.wait()
    except asyncio.CancelledError:
        await _end_cancelled(proc)
        raise


async def _start_or_end(
    start: Coroutine[Any, Any, asyncio.subprocess.Process],
    end: Callable[[asyncio.subprocess.Process], Coroutine[Any, Any, None]],
) -> asyncio.subprocess.Process:
    """Await `start`; a cancel that arrives meanwhile waits for the handle, calls `end` on it and is
    raised after that."""
    starting = asyncio.ensure_future(start)
    try:
        return await asyncio.shield(starting)
    except asyncio.CancelledError:
        while not starting.done():  # a further cancel must not lose the handle either
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait([starting])
        if not starting.cancelled() and starting.exception() is None:
            await end(starting.result())
        raise


async def _end_group_and_close(proc: asyncio.subprocess.Process) -> None:
    try:
        await end_process_group(proc)
    finally:
        _close_pipes(proc)


async def start_group(
    start: Coroutine[Any, Any, asyncio.subprocess.Process],
) -> asyncio.subprocess.Process:
    """Await `start`, which starts a process with `start_new_session=True`.

    The process runs before `start` returns, while its pipes are still being connected, so a cancel
    that arrives then waits for the handle, ends the whole process group and is raised after it."""
    return await _start_or_end(start, _end_group_and_close)


async def start_in_dop_group(
    start: Coroutine[Any, Any, asyncio.subprocess.Process],
) -> asyncio.subprocess.Process:
    """Await `start`, which starts a process without pipes in dopflow's process group.

    The process runs before `start` returns, so a cancel that arrives then waits for the handle,
    ends the process and what runs below it as `wait_or_end` does and is raised after that."""
    return await _start_or_end(start, _end_cancelled)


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
