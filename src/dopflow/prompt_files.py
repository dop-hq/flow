"""Whether a `prompt` or `resume_prompt` value names a file or is the prompt text itself."""

from __future__ import annotations

import errno
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
"""A `{{a.b}}` placeholder of a template."""


def prompt_files(value: str, bases: Sequence[Path], *, template: str) -> Iterator[Path]:
    """The files `value` names, relative to each of `bases` in turn; none for inline prompt text.

    `template` is the prompt value as the workflow writes it, and `value` is what it renders to
    (or `template` itself where nothing is rendered).
    A template without a placeholder names any path, and a value too long for the filesystem to
    hold as a path names no file.
    With a placeholder, `value` may hold task text, so it names only a file that lies, with `..`
    and links resolved, inside one of `bases` or inside the folder that the template's literal
    text before the first placeholder names.
    A path that cannot be examined names no file then.

    Raises:
        OSError: A path of a template without a placeholder cannot be examined, such as one below
            a directory without access.
    """
    placeholder = PLACEHOLDER.search(template)
    for base in bases:
        candidate = base / value
        try:
            found = candidate.is_file()
            if found and placeholder:
                found = _lies_inside(candidate, base, bases, template[: placeholder.start()])
        except OSError as exc:
            if not placeholder and exc.errno != errno.ENAMETOOLONG:
                raise
            continue
        if found:
            yield candidate


def _lies_inside(file: Path, base: Path, bases: Sequence[Path], prefix: str) -> bool:
    """Whether `file` lies inside one of `bases`, or inside the folder that `prefix` names below `base`."""
    folder, slash, _ = prefix.rpartition("/")
    roots = [*bases, base / (folder or "/")] if slash else bases
    target = file.resolve()
    return any(target.is_relative_to(root.resolve()) for root in roots)
