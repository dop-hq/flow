"""Whether a `prompt` or `resume_prompt` value names a file or is the prompt text itself."""

from __future__ import annotations

import errno
from collections.abc import Iterable, Iterator
from pathlib import Path


def prompt_files(value: str, bases: Iterable[Path]) -> Iterator[Path]:
    """The files `value` names, relative to each of `bases` in turn; none for inline prompt text.

    A value too long for the filesystem to hold as a path names no file.

    Raises:
        OSError: A path cannot be examined for another reason, such as a directory without access.
    """
    for base in bases:
        candidate = base / value
        try:
            found = candidate.is_file()
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            continue
        if found:
            yield candidate
