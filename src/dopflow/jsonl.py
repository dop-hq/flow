"""Line-per-record JSON files (`events.jsonl`, `moves.jsonl`, …): reading and appending.

A line ends at `\n` alone. JSON leaves U+2028, U+2029 and U+0085 unescaped inside a string, so a
reader must not split at them (`str.splitlines` does).

A write cut off by a crash or a full disk leaves a torn last line without its `\n`. Readers skip it,
and the next append drops it, so it never ends up in the middle of the file.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any


def split_lines(text: str) -> list[str]:
    """The lines of `text`, split at `\n` alone; no empty line follows a final `\n`."""
    lines = text.split("\n")
    if not lines[-1]:
        lines.pop()
    return lines


def read_records(path: Path) -> list[Any]:
    """The parsed records of `path`, in file order; a torn last line is left out.

    Raises:
        FileNotFoundError: there is no such file.
        ValueError: a line that ends with `\n` is no JSON.
    """
    *lines, last = path.read_bytes().split(b"\n")
    records = [json.loads(line) for line in lines if line.strip()]
    if _is_json(last):
        records.append(json.loads(last))
    return records


def append_line(path: Path, line: str) -> None:
    """Append `line` and its `\n` to `path`, after ending or dropping an unterminated last line.

    Appenders of one file take turns through a lock on it, so an unterminated last line is never
    another process's write in progress.
    """
    with path.open("a+b", buffering=0) as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # released when the file closes
        data = memoryview(_repair(fh.fileno()) + line.encode("utf-8") + b"\n")
        while data:
            data = data[fh.write(data) :]


def _is_json(line: bytes) -> bool:
    try:
        json.loads(line)
    except ValueError:  # includes a line cut inside a UTF-8 character
        return False
    return True


def _repair(fd: int) -> bytes:
    """Cuts a torn last line off the file; returns what to write before the next line: the missing
    `\n` of a last line that is a whole record, else nothing."""
    size = os.fstat(fd).st_size
    if size == 0 or os.pread(fd, 1, size - 1) == b"\n":
        return b""
    start = size
    last = b""
    while start > 0 and b"\n" not in last:
        step = min(start, 65536)
        start -= step
        last = os.pread(fd, step, start) + last
    last = last[last.rfind(b"\n") + 1 :]
    if _is_json(last):
        return b"\n"
    os.ftruncate(fd, size - len(last))
    return b""
