"""Whether a `prompt` or `resume_prompt` value names a file or is the prompt text itself."""

from __future__ import annotations

import contextlib
import errno
import glob
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path

PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
"""A `{{a.b}}` placeholder of a template."""

frozen_prompts: ContextVar[dict[Path, str] | None] = ContextVar("dopflow_frozen_prompts", default=None)
"""The prompt files a wave holds as they were, by resolved path; None outside a wave, where every
file is read as it is on disk."""


def snapshot_prompts(refs: Iterable[str], bases: Sequence[Path]) -> dict[Path, str]:
    """The text of every file below `bases` that a prompt value of `refs` names or, with
    placeholders, can name. A file that cannot be read is left out; the step that sends it reports it."""
    texts: dict[Path, str] = {}
    for ref in refs:
        templated = PLACEHOLDER.search(ref) is not None
        if templated:
            # inline text holds whitespace; a value of placeholders alone names no file to hold
            pattern = "*".join(glob.escape(part) for part in PLACEHOLDER.split(ref)[::2])
            if pattern != "".join(pattern.split()) or not pattern.strip("*/") or Path(pattern).is_absolute():
                continue
        for base in bases:
            with contextlib.suppress(OSError, ValueError):
                for file in base.glob(pattern) if templated else (base / ref,):
                    with contextlib.suppress(OSError, UnicodeDecodeError):
                        if file.is_file():
                            texts.setdefault(file.resolve(), file.read_text(encoding="utf-8"))
    return texts


def _frozen(file: Path, held: Mapping[Path, str] | None) -> str | None:
    return None if not held else held.get(file.resolve())


def read_prompt_text(file: Path) -> str:
    """The text of the prompt file `file`: as the running wave holds it, else as on disk."""
    text = _frozen(file, frozen_prompts.get())
    return file.read_text(encoding="utf-8") if text is None else text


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
            found = candidate.is_file() or _frozen(candidate, frozen_prompts.get()) is not None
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
