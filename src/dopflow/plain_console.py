"""The console `dop` prints through."""

from __future__ import annotations

import re
from collections.abc import Iterable

from rich.console import Console, ConsoleOptions, RenderableType
from rich.segment import Segment

# whole escape sequences (CSI, OSC) first, so nothing of a colored log line remains; then any other
# control character except the line break
_CONTROL = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)"
    r"|[\x00-\x09\x0b-\x1f\x7f-\x9f]"
)


class PlainTextConsole(Console):
    """A console that prints text without the control characters in it.

    Session output, errors, reasons and titles come from runners and boards, and an escape sequence
    in them would steer the operator's terminal. Links go too: rich writes a link's target into an
    escape sequence, and no dop output uses one. Other styles and rich's cursor control stay.
    """

    def render(self, renderable: RenderableType, options: ConsoleOptions | None = None) -> Iterable[Segment]:
        for text, style, control in super().render(renderable, options):
            if style is not None and style.link is not None:
                style = style.update_link(None)
            yield Segment(text if control else _CONTROL.sub("", text), style, control)
