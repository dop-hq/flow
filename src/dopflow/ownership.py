"""One process owns a run at a time.

An owner holds an exclusive `flock` on a file of the runs directory until it is done. The kernel
drops the lock when the process ends, however it ends, so the run of a dead owner is free at once.
The processes an owner starts do not inherit the lock. Three things are owned: a run, a lane (so two
new runs of one task never share it) and the runs directory, by its one wave or scheduler. The file
names the owner for whoever is refused. The owner removes it when done, and with it the directories
it had to make that are still empty, so a runs directory keeps a lock file only while it is held or
after its holder died, and a run that is refused before its first event leaves nothing."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

RUN_LOCK = "owner.lock"
"""In a run directory: held by the process that runs or closes the run."""
RUNS_DIR_LOCK = "scheduler.lock"
"""Under the runs directory: held by its running wave or scheduler."""


class OwnedElsewhere(RuntimeError):
    """Another process owns what was asked for; `pid` names it, None when the lock file does not."""

    def __init__(self, message: str, *, pid: int | None) -> None:
        super().__init__(message)
        self.pid = pid


class Ownership:
    """A held lock."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._record: dict[str, Any] = {"pid": os.getpid(), "command": _command()}

    def note(self, **info: Any) -> None:
        """Add `info` to what the lock file tells a refused process about this owner."""
        self._record.update(info)
        os.ftruncate(self._fd, 0)
        os.pwrite(self._fd, json.dumps(self._record).encode(), 0)


def _command() -> str:
    program = Path(sys.argv[0]).name
    return shlex.join(["dop" if program == "__main__.py" else program, *sys.argv[1:]])


def _read_record(path: Path) -> dict[str, Any]:
    """The owner record of the held lock `path`, empty when it cannot be read."""
    for _ in range(20):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.01)  # the owner is about to write it
            continue
        if isinstance(record, dict):
            return record
    return {}


@contextlib.contextmanager
def _lock(path: Path, refusal: Callable[[str, dict[str, Any]], str]) -> Iterator[Ownership]:
    """Hold `path` locked; when another holds it, raise `OwnedElsewhere` with the message `refusal`
    builds from the owner's name and record."""
    made: list[Path] = []  # deepest first
    while True:
        made = [d for d in path.parents if not d.exists()] or made
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)  # not inheritable, as every fd Python opens
        except FileNotFoundError:
            continue  # an owner that left removed the empty directory it had made
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            record = _read_record(path)
            pid = record.get("pid")
            owner = f"pid {pid} ({record.get('command')})" if pid else "another process"
            raise OwnedElsewhere(refusal(owner, record), pid=pid) from None
        if _names(path, fd):
            break
        os.close(fd)  # its owner removed it between the open and the lock: lock the file there now
    try:
        ownership = Ownership(fd)
        ownership.note()
        yield ownership
    finally:
        path.unlink(missing_ok=True)  # before the close, which releases the lock
        os.close(fd)
        with contextlib.suppress(OSError):  # not empty: it holds what the owner wrote
            for directory in made:
                directory.rmdir()


def _names(path: Path, fd: int) -> bool:
    """Whether `path` still names the file open as `fd`."""
    try:
        return os.path.samestat(os.stat(path), os.fstat(fd))
    except FileNotFoundError:
        return False


def run_lock(runs_dir: Path, run_id: str) -> contextlib.AbstractContextManager[Ownership]:
    """Own the run `run_id`, or raise `OwnedElsewhere`."""
    return _lock(runs_dir / run_id / RUN_LOCK, lambda owner, _: f"run {run_id} is in progress: {owner} owns it")


def run_owned(runs_dir: Path, run_id: str) -> bool:
    """Whether a process owns the run `run_id` now. Takes no ownership: the probe is a shared lock
    released at once."""
    try:
        fd = os.open(runs_dir / run_id / RUN_LOCK, os.O_RDONLY)
    except OSError:
        return False  # no lock file: nobody holds it
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)  # releases the lock
    return False


def lane_lock(runs_dir: Path, lane: str) -> contextlib.AbstractContextManager[Ownership]:
    """Own the lane `lane`, or raise `OwnedElsewhere`; its owner notes the `run_id` it runs there."""

    def refusal(owner: str, record: dict[str, Any]) -> str:
        if run_id := record.get("run_id"):
            return f"run {run_id} is in progress on lane {lane}: {owner} owns it"
        return f"lane {lane} is in use: {owner} owns it"

    return _lock(runs_dir / f"{quote(lane, safe='')}.lock", refusal)


def runs_dir_lock(runs_dir: Path) -> contextlib.AbstractContextManager[Ownership]:
    """Own the runs directory as its wave or scheduler, or raise `OwnedElsewhere`."""

    def refusal(_: str, record: dict[str, Any]) -> str:
        named = f"pid {record.get('pid')}: {record.get('command')}" if record else "another process"
        return f"another scheduler ({named}) is running on {runs_dir}"

    return _lock(runs_dir / RUNS_DIR_LOCK, refusal)
