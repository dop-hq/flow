"""A scrollable window onto the live `dop status` frame.

The alternate screen has no scrollback, so a frame taller than the terminal is cut off.
`ScrollView` shows as many lines of the frame as fit and a hint line below them, and `read_key`
turns the bytes of a key press into a scroll command.
"""

from __future__ import annotations

import os
import select
from collections.abc import Iterator
from typing import Any

from rich.console import Console, ConsoleOptions, RenderableType
from rich.segment import Segment
from rich.text import Text

# Escape sequences (xterm and application mode) mapped to commands.
_KEYS: dict[bytes, str] = {
    b"\x1b[A": "up",
    b"\x1bOA": "up",
    b"\x1b[B": "down",
    b"\x1bOB": "down",
    b"\x1b[5~": "pgup",
    b"\x1b[6~": "pgdn",
    b"\x1b[H": "home",
    b"\x1bOH": "home",
    b"\x1b[1~": "home",
    b"\x1b[F": "end",
    b"\x1bOF": "end",
    b"\x1b[4~": "end",
    b"k": "up",
    b"j": "down",
    b" ": "pgdn",
    b"g": "home",
    b"G": "end",
    b"d": "toggle_done",
    b"u": "toggle_unfinished",
    b"t": "toggle_tail",
    b"e": "toggle_events",
    b"s": "toggle_stop",
    b"q": "quit",
}


def read_key(fd: int, timeout: float) -> str | None:
    """Wait up to `timeout` seconds for a key on `fd`; return its command or None."""
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    data = os.read(fd, 32)
    if data == b"":
        return "quit"
    if data == b"\x03":
        raise KeyboardInterrupt
    return _KEYS.get(data)


class ScrollView:
    """Renders `frame`, cropped to the console height from line `offset` on."""

    def __init__(self, frame: RenderableType, *, footer: str | None = None) -> None:
        self.frame = frame
        self.footer = footer
        self.offset = 0
        self._page = 1
        self._max = 0

    def scroll(self, command: str) -> None:
        step = {"up": -1, "down": 1, "pgup": -self._page, "pgdn": self._page}.get(command)
        if step is not None:
            self.offset += step
        elif command == "home":
            self.offset = 0
        elif command == "end":
            self.offset = self._max
        self.offset = max(0, min(self.offset, self._max))

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> Iterator[Any]:
        height = options.height or console.height
        lines = console.render_lines(self.frame, options.update(height=None), pad=False)
        if self.footer is None and len(lines) <= height:
            self._max = self.offset = 0
            for line in lines:
                yield from line
                yield Segment.line()
            return
        window = max(1, height - 1)
        self._page = max(1, window - 1)
        if len(lines) <= window:
            self._max = self.offset = 0
            for line in lines:
                yield from line
                yield Segment.line()
            for _ in range(window - len(lines)):
                yield Segment.line()
            hint_text = self.footer or ""
        else:
            self._max = len(lines) - window
            self.offset = max(0, min(self.offset, self._max))
            for line in lines[self.offset : self.offset + window]:
                yield from line
                yield Segment.line()
            span = f"lines {self.offset + 1}-{self.offset + window} of {len(lines)}"
            suffix = self.footer or "↑/↓ PgUp/PgDn Home/End scroll · q quit"
            hint_text = f"{span} · {suffix}"
        hint = Text(
            hint_text,
            style="reverse",
            no_wrap=True,
            overflow="crop",
        )
        yield from console.render(hint, options.update(height=1))
