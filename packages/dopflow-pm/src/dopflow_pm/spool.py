"""The inbox spool: notifier envelopes on disk until the daemon has delivered them.

`inbox.jsonl` takes new envelopes, one per line. The daemon moves it to `inbox.draining.jsonl`,
which only it writes, and drops each line once its message is out. A lock file keeps an append and
the move apart, so no line lands in a file the daemon already took.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold the exclusive `flock` of the lock file `path`, across processes and threads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def atomic_write(path: Path, data: bytes) -> None:
    """Replace `path` with `data` in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def draining_path(inbox: Path) -> Path:
    return inbox.with_name("inbox.draining.jsonl")


def rejected_path(inbox: Path) -> Path:
    return inbox.with_name("inbox.rejected.jsonl")


def append(inbox: Path, data: bytes) -> None:
    """Append the envelope lines `data` to the inbox."""
    if not data.endswith(b"\n"):
        data += b"\n"
    with locked(inbox.with_name("inbox.lock")), inbox.open("ab") as fh:
        fh.write(data)


def take(inbox: Path) -> Path | None:
    """The file of envelopes to deliver next: what an earlier drain left, else the inbox, moved
    aside; None when both are empty."""
    draining = draining_path(inbox)
    with locked(inbox.with_name("inbox.lock")):
        if not draining.is_file():
            if not inbox.is_file():
                return None
            os.replace(inbox, draining)
    return draining


def lines(path: Path) -> list[bytes]:
    return [line for line in path.read_bytes().split(b"\n") if line.strip()]


def keep(path: Path, remaining: list[bytes]) -> None:
    """Leave `remaining` in the taken file `path`; remove it when nothing remains."""
    if remaining:
        atomic_write(path, b"\n".join(remaining) + b"\n")
    else:
        path.unlink(missing_ok=True)
