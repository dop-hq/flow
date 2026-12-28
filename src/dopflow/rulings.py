"""Which paragraphs of a task's notes are rulings: the rule of the prompts and of `dop board show`."""

from __future__ import annotations

import re
from typing import Any

_RULING_START = re.compile(r"(?:Ruling|Operator|Author ruling)\b")


def rulings(notes: Any) -> list[str]:
    """The ruling paragraphs of a task's notes (`meta["notes"]`, one string or a list of notes):
    each blank-line separated paragraph that starts with `Ruling`, `Operator` or `Author ruling`
    (case-sensitive)."""
    if not notes:
        return []
    texts = [notes] if isinstance(notes, str) else [str(n) for n in notes]
    paragraphs = (p.strip() for text in texts for p in re.split(r"\n\s*\n", text))
    return [p for p in paragraphs if _RULING_START.match(p)]
