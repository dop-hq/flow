"""Notifier registry (the `dopflow.notifiers` entry points) and the re-anchoring of findings.

A notifier turns round and run events into messages; policy.yaml names the ones a machine uses
under `notifiers`. The core only emits events: no reporting target lives here.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, cast

from dopflow.plugins import check_contract
from dopflow.protocols import Notifier, NotifierEvent

NOTIFIER_GROUP = "dopflow.notifiers"
# the runs directory of the engine that notifies, in the environment while `notify` runs
RUNS_DIR_ENV = "DOP_RUNS_DIR"


def available_notifiers() -> list[str]:
    """The names of the installed notifiers, sorted."""
    return sorted({ep.name for ep in entry_points(group=NOTIFIER_GROUP)})


def load_notifier(name: str) -> Notifier:
    """The notifier registered as `name`, built without arguments."""
    for ep in entry_points(group=NOTIFIER_GROUP):
        if ep.name == name:
            factory = ep.load()
            check_contract("notifier", name, factory)
            return cast(Notifier, factory())
    raise KeyError(f"unknown notifier '{name}' (installed: {', '.join(available_notifiers())})")


def load_notifiers(names: list[str]) -> list[Notifier]:
    """The notifiers `names` lists, in order."""
    return [load_notifier(name) for name in names]


@contextmanager
def exported_runs_dir(runs_dir: Path) -> Iterator[None]:
    """`$DOP_RUNS_DIR` names `runs_dir` inside the block and is as before after it."""
    before = os.environ.get(RUNS_DIR_ENV)
    os.environ[RUNS_DIR_ENV] = str(runs_dir)
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(RUNS_DIR_ENV, None)  # a notifier may have removed it
        else:
            os.environ[RUNS_DIR_ENV] = before


def notify_all(
    notifiers: list[Notifier], event: NotifierEvent, *, on_failure: Callable[[str, str, str], None]
) -> None:
    """Hand `event` to each notifier. A notifier that raises is reported through
    `on_failure(notifier name, event kind, error)` and never stops the others or the caller."""
    for notifier in notifiers:
        try:
            notifier.notify(event)
        except Exception as exc:  # noqa: BLE001 - a notifier must not fail the run or the round
            on_failure(
                str(getattr(notifier, "name", type(notifier).__name__)),
                event.kind,
                str(exc) or type(exc).__name__,
            )


# ------------------------------------------------------------------ re-anchoring

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

Hunk = tuple[int, int, int, int]
"""`(old start, old count, new start, new count)` of one hunk of a zero-context diff."""


def parse_hunks(diff: str) -> list[Hunk]:
    """The hunks of a `git diff --unified=0` of one file."""
    hunks: list[Hunk] = []
    for line in diff.splitlines():
        if m := _HUNK.match(line):
            old_start, old_count, new_start, new_count = m.groups()
            hunks.append(
                (
                    int(old_start),
                    1 if old_count is None else int(old_count),
                    int(new_start),
                    1 if new_count is None else int(new_count),
                )
            )
    return hunks


def shift_line(hunks: list[Hunk], line: int) -> int | None:
    """The new line number of old line `line`, or None when a hunk changed it.

    A hunk wholly before the line moves it by the hunk's offset (new count minus old count). A pure
    insertion (old count 0) sits after old line `old start`: a line up to it is not moved."""
    offset = 0
    for old_start, old_count, _new_start, new_count in hunks:
        if old_count == 0:
            if line <= old_start:
                break
        elif line < old_start:
            break
        elif line < old_start + old_count:
            return None
        offset += new_count - old_count
    return line + offset


def reanchor_findings(
    findings: list[dict[str, Any]], hunks_of: Callable[[str], list[Hunk]]
) -> list[dict[str, Any]]:
    """`findings` anchored to the landed commit, as `hunks_of(file)` (the hunks between lane tip and
    landed file) says: a line outside the hunks moves by their offset; a line inside a changed hunk
    becomes a finding of the file (no `line`) with `changed_during_landing: true`. A finding
    without file or line stays as it is."""
    anchored: list[dict[str, Any]] = []
    for finding in findings:
        file, line = finding.get("file"), finding.get("line")
        if (
            not isinstance(file, str)
            or not file
            or isinstance(line, bool)
            or not isinstance(line, int)
        ):
            anchored.append(dict(finding))
            continue
        moved = shift_line(hunks_of(file), line)
        if moved is None:
            anchored.append(
                {
                    **{k: v for k, v in finding.items() if k != "line"},
                    "changed_during_landing": True,
                }
            )
        else:
            anchored.append({**finding, "line": moved})
    return anchored


def git_hunks(repo: Path, tip: str, landed: str) -> Callable[[str], list[Hunk]]:
    """`hunks_of` for `reanchor_findings`: the hunks `git diff tip landed -- <file>` shows in `repo`."""

    def hunks_of(file: str) -> list[Hunk]:
        proc = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "diff",
                "--unified=0",
                "--no-color",
                "--no-ext-diff",
                "--no-renames",
                tip,
                landed,
                "--",
                file,
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        # a path git cannot diff (outside the repository, unknown to both commits) has no hunks:
        # its finding stays as the agent wrote it
        return parse_hunks(proc.stdout) if proc.returncode == 0 else []

    return hunks_of
