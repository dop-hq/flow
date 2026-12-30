"""Which paragraphs of a task's notes are rulings, and how a note names the session that wrote it:
the rules of the prompts and of `dop board show`."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from dopflow.plain_console import printable

_RULING_START = re.compile(r"(?:Ruling|Operator|Author ruling)\b")
# the mark `signed` puts in front of a paragraph: `[run <run id>]` or `[run <run id>, node <node id>]`
_MARK_START = re.compile(r"\[run [^\]\n]*\]")
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")
# control and format characters and marks on another character: a reader sees none of them
_UNSEEN = frozenset({"Cc", "Cf", "Mn"})


def _paragraphs(notes: Any) -> list[str]:
    if not notes:
        return []
    texts = [notes] if isinstance(notes, str) else [str(n) for n in notes]
    return [p.strip() for text in texts for p in _PARAGRAPH_BREAK.split(text) if p.strip()]


def rulings(notes: Any) -> list[str]:
    """The ruling paragraphs of a task's notes (`meta["notes"]`, one string or a list of notes):
    each blank-line separated paragraph that starts with `Ruling`, `Operator` or `Author ruling`
    (case-sensitive)."""
    return [p for p in _paragraphs(notes) if _RULING_START.match(p)]


def marked(notes: Any) -> list[str]:
    """The paragraphs of a task's notes that start with the mark `signed` writes: none is a ruling."""
    return [p for p in _paragraphs(notes) if _MARK_START.match(p)]


def signed(text: str, run_id: str, node_id: str | None = None, *, first: bool = True) -> str:
    """`text` with the mark `[run <run_id>, node <node_id>]` in front of each of its paragraphs,
    without `first` of each but its first one. A marked paragraph is no ruling.

    Every paragraph is marked whatever it starts with, so no spelling leaves one unmarked. A
    paragraph ends at each line that holds no letter A to Z a reader sees, one that looks blank
    included. Every line break becomes `\\n`, so a board that reads one of another kind as a line
    break finds no paragraph the mark is missing on."""
    mark = f"[run {run_id}, node {node_id}]" if node_id else f"[run {run_id}]"
    lines = text.splitlines()
    opens, leads = True, True  # whether a paragraph can start on this line, and is the first one
    for index, line in enumerate(lines):
        body = line.lstrip()
        if body and opens:
            if first or not leads:
                lines[index] = f"{line[: len(line) - len(body)]}{mark} {body}"
            leads = False
        opens = not re.search("[A-Za-z]", _seen(printable(line)))
    return "\n".join(lines)


def _seen(line: str) -> str:
    """`line` without its control and format characters and the marks on another character."""
    return "".join(char for char in line if unicodedata.category(char) not in _UNSEEN)
