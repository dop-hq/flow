"""The terminal `dop run` is attached to, as interactive exec nodes share it with `--log`, and
what is safe to print on it."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any


def printable(text: str) -> str:
    """`text` with each unprintable character (control, direction override, surrogate) written as its
    escape, so that printing it changes nothing on the terminal."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text)


def attached_terminal() -> bool:
    """Whether `dop run` reads from and writes to a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


class Terminal:
    """Hands the terminal to one interactive command at a time.

    While a command has it, calls to the functions wrapped by `defer` (the `--log` printer and
    every other journal observer) wait in order and run when the command ends, so no log line
    scrolls a prompt away or lands in the middle of an answer."""

    def __init__(self, attached: Callable[[], bool] | None = None) -> None:
        self.attached: Callable[[], bool] = attached or attached_terminal
        self._lock: asyncio.Lock | None = None
        self._held = False
        self._pending: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    @property
    def lock(self) -> asyncio.Lock:
        """Held by an interactive node from its decision whether a terminal is attached to its end."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def defer[F: Callable[..., Any]](self, fn: F) -> F:
        """`fn`, held back while a command has the terminal."""

        def call(*args: Any) -> Any:
            if self._held:
                self._pending.append((fn, args))
                return None
            return fn(*args)

        return call  # type: ignore[return-value]

    @asynccontextmanager
    async def handed_over(self) -> AsyncIterator[None]:
        """The command runs on the terminal; deferred calls run after it, in their order."""
        self._held = True
        try:
            yield
        finally:
            self._held = False
            pending, self._pending = self._pending, []
            for fn, args in pending:
                fn(*args)
