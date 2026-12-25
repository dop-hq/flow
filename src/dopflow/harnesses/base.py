"""Shared plumbing of harness adapters: an injectable process spawner and the usual tier efforts."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Protocol

from dopflow.lane_env import lane_environment
from dopflow.processes import read_into, read_until_exit, start_group

LineCallback = Callable[[str], None]

CANCEL_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def ended_by_cancel(returncode: int) -> bool:
    """True when a runner process ended by SIGINT or SIGTERM: killed by the signal (a negative
    exit code) or exiting with 128 + the signal number, as shells and node do."""
    return any(returncode in (-sig, 128 + sig) for sig in CANCEL_SIGNALS)


TIER_EFFORTS: dict[str, str] = {"mechanical": "low", "standard": "medium", "reasoning": "high"}


def tier_effort(tier: str | None) -> str | None:
    """The `--effort` value of a runner whose efforts are `low`/`medium`/`high` for a node of
    `tier`; None for no tier or another tier, so the runner's own default applies."""
    return TIER_EFFORTS.get(tier) if tier else None


MAX_ARGUMENT_BYTES = 128 * 1024 - 1
"""The most bytes one argument of a process may hold: Linux caps an argument at 128 KiB, its
terminating null byte included."""


def fits_one_argument(text: str) -> bool:
    """True when `text` can be passed to a process as one argument (`MAX_ARGUMENT_BYTES`)."""
    return len(text.encode("utf-8", errors="surrogateescape")) <= MAX_ARGUMENT_BYTES


@dataclass
class ProcessResult:
    """Outcome of one harness subprocess: exit code, stdout lines (NDJSON) and stderr text."""

    returncode: int
    lines: list[str] = field(default_factory=list)
    stderr: str = ""


class ProcessSpawner(Protocol):
    """Runs one harness CLI invocation, streaming stdout lines to `on_line` as they arrive.

    No process of the invocation outlives the call, however it ends; an exception of `on_line`
    is raised to the caller. The process reads `stdin` as its standard input, which is closed
    without it. An adapter passes `stdin` only when it has something to hand over."""

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: dict[str, str],
        on_line: LineCallback | None = None,
        withhold_credentials: Sequence[str] | None = None,
        stdin: str | None = None,
    ) -> ProcessResult: ...


@contextlib.contextmanager
def _input_file(text: str | None) -> Iterator[IO[bytes] | int]:
    """What a process takes as its standard input: a file holding `text`, or the null device."""
    if text is None:
        yield asyncio.subprocess.DEVNULL
        return
    with tempfile.TemporaryFile() as fh:
        fh.write(text.encode("utf-8", errors="replace"))
        fh.seek(0)
        yield fh


async def default_process_spawner(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    on_line: LineCallback | None = None,
    withhold_credentials: Sequence[str] | None = None,
    stdin: str | None = None,
) -> ProcessResult:
    """Spawn `argv` with the lane environment and stream its stdout line by line.

    The process runs in a process group of its own, which ends with the call: when the process
    exits, when reading its output raises (an exception of `on_line` included) and on cancel, also
    a cancel that arrives while the process starts. `stdin` reaches the process through an unnamed
    temporary file; without it the standard input is closed."""
    with _input_file(stdin) as source:
        proc = await start_group(
            asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=lane_environment(env, withhold_credentials=withhold_credentials),
                stdin=source,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=64 * 1024 * 1024,
                start_new_session=True,
            )
        )
    lines: list[str] = []

    async def _read_stdout() -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            lines.append(line)
            if on_line is not None:
                on_line(line)

    assert proc.stderr is not None
    err = bytearray()
    await read_until_exit(proc, _read_stdout(), read_into(proc.stderr, err))
    assert proc.returncode is not None
    return ProcessResult(returncode=proc.returncode, lines=lines, stderr=err.decode("utf-8", errors="replace"))
