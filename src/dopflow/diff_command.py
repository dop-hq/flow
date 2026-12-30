"""`dop diff`: what a run has changed, as Markdown.

An unfinished run shows its lane against the base it started from, a landed run its landed commit.
The workspace provider reads both (`lane_diff`, `commit_diff`); this module picks which of the two
the journals ask for and prints it. A diff is outside text: it prints without control characters and
inside a code block it cannot end. Reads only.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from dopflow.journal import RunStartedEvent
    from dopflow.protocols import LaneDiff, WorkspaceProvider

MAX_LINES = 3000  # of the diff blocks together
MAX_CHARS = 200_000
MAX_FILES = 500  # of the file list

# control characters but tab and newline, and those that reorder or break a line in a viewer
_UNPRINTABLE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


class NothingToShow(LookupError):
    """The run has neither a lane nor a landed commit to show; the message says why."""


def _printable(text: str) -> str:
    return _UNPRINTABLE.sub("", text)


def code_span(text: str) -> str:
    """`text` as a code span on one line, whatever backticks or line breaks it holds."""
    text = _printable(text).replace("\n", "�").replace("\t", " ")
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


# ------------------------------------------------------------------ finding what to show


def _starts(run_dir: Path) -> list[RunStartedEvent]:
    """The `run_started` events of a run, without reading the rest of its journal."""
    from dopflow.journal import RunStartedEvent, parse_event
    found = []
    with (run_dir / "events.jsonl").open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"run_started"' not in line:
                continue
            try:
                event = parse_event(json.loads(line))
            except ValueError:
                continue  # a line still being written
            if isinstance(event, RunStartedEvent):
                found.append(event)
    return found


def _lane_of(start: RunStartedEvent) -> str:
    return f"wave-{start.run_id}" if start.wave_units is not None else f"lane-{start.only_task}"


def _later_owner(runs_dir: Path, run_id: str, lane: str, since: str) -> str | None:
    """The run that last started on `lane` after `since`: the lane holds its work now."""
    from dopflow.journal import list_run_journals
    owner: tuple[str, str] | None = None
    for journal in list_run_journals(runs_dir):
        if journal.run_id == run_id:
            continue
        for start in _starts(journal.run_dir):
            if _lane_of(start) == lane and start.ts > since and (owner is None or start.ts > owner[0]):
                owner = (start.ts, journal.run_id)
    return owner[1] if owner else None


def run_diff(runs_dir: Path, run_id: str, provider: WorkspaceProvider) -> tuple[str, LaneDiff]:
    """What `run_id` has changed: a heading that says what is compared, and the diff.

    Raises:
        NothingToShow: no such run, or it has neither a lane of its own nor a landed commit.
    """
    from dopflow.journal import EventJournal, NodeCompletedEvent, RunStartedEvent
    # a run id names a directory of the runs directory, never a path
    named = run_id not in ("", ".", "..") and Path(run_id).name == run_id
    if not named or not (runs_dir / run_id / "events.jsonl").is_file():
        raise NothingToShow(f"no run {run_id} in {runs_dir}")
    events = EventJournal(runs_dir / run_id).read_events()
    starts = [e for e in events if isinstance(e, RunStartedEvent)]
    if not starts:
        raise NothingToShow(f"run {run_id} has not started: no lane and no landed commit")
    lane_diff = getattr(provider, "lane_diff", None)
    commit_diff = getattr(provider, "commit_diff", None)
    if lane_diff is None or commit_diff is None:
        raise NothingToShow(f"the {provider.name} workspace provider cannot show a diff")

    state = EventJournal(runs_dir / run_id).reconstruct()
    landed = next((e.base_head for e in reversed(events) if isinstance(e, NodeCompletedEvent) and e.base_head), None)
    lane = _lane_of(starts[0])
    owner = None
    if landed is None or state.status != "completed":
        owner = _later_owner(runs_dir, run_id, lane, starts[-1].ts)
        if owner is None and (diff := lane_diff(lane, starts[0].base_commit, starts[0].base_name)) is not None:
            return f"{code_span(run_id)} · lane {code_span(lane)} against {code_span(diff.base[:12])}", diff
    gone = f"no lane {lane}" + (f" of its own (run {owner} took it over)" if owner else "")
    if landed is None:
        raise NothingToShow(f"run {run_id} has {gone} and no landed commit")
    diff = commit_diff(landed)
    if diff is None:
        raise NothingToShow(f"run {run_id} has {gone}, and its landed commit {landed[:12]} is not in the repository")
    return f"{code_span(run_id)} · landed commit {code_span(landed[:12])} {code_span(diff.subject)}", diff


# ------------------------------------------------------------------ rendering


def _cut(patch: str) -> tuple[list[str], int, int]:
    """One block per `diff --git` section, as far as the limits allow, with the number of lines left
    out and of all lines."""
    from dopflow.session_view import fenced
    sections: list[list[str]] = []
    for line in _printable(patch).removesuffix("\n").split("\n") if patch else []:
        if line.startswith("diff --git ") or not sections:
            sections.append([])
        sections[-1].append(line)
    total = sum(len(s) for s in sections)
    blocks: list[str] = []
    lines, chars, full = 0, 0, False
    for section in sections:
        shown: list[str] = []
        for line in section:
            full = full or lines >= MAX_LINES or chars + len(line) > MAX_CHARS
            if full:
                break
            shown.append(line)
            lines, chars = lines + 1, chars + len(line)
        if shown:
            blocks.append(fenced("\n".join(shown), "diff"))
    return blocks, total - lines, total


_NOT_COMPARED = "filtered, not compared"


def _file_line(path: str, added: int | None, deleted: int | None) -> str:
    counts = "binary" if added is None or deleted is None else f"+{added} −{deleted}"
    return f"- {code_span(path)} {counts}"


def _capped(lines: list[str]) -> list[str]:
    """The first `MAX_FILES` lines of a file list, then how many more there are."""
    more = len(lines) - MAX_FILES
    return [*lines[:MAX_FILES], f"- … and {more} more files"] if more > 0 else lines


def render(heading: str, diff: LaneDiff) -> str:
    """The file list with line counts, then one `diff` block per file."""
    from dopflow.session_view import fenced
    out = [heading, ""]
    if diff.problem:
        out += ["Some files could not be read and are missing:", "", fenced(_printable(diff.problem)), ""]
    listed = {f.path for f in diff.files}
    not_compared = set(diff.not_compared)
    unknown = [code_span(path) for path in diff.not_compared if path not in listed]
    if diff.files:
        added = sum(f.added or 0 for f in diff.files)
        deleted = sum(f.deleted or 0 for f in diff.files)
        out += [f"**Files** {len(diff.files)} · +{added} −{deleted}", ""]
        out += _capped(
            [
                f"- {code_span(f.path)} {_NOT_COMPARED}" if f.path in not_compared else _file_line(f.path, f.added, f.deleted)
                for f in diff.files
            ]
        )
    else:
        out.append("No other change." if unknown else "No change.")
    if unknown:
        out += ["", "Filtered, not compared: a filter converts these files and `dop diff` starts none, so whether they changed is open.", ""]
        out += _capped([f"- {path}" for path in unknown])
    blocks, missing, total = _cut(diff.patch)
    for block in blocks:
        out += ["", block]
    if missing:
        out += ["", f"Cut: {missing} of {total} diff lines are not shown."]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ command


def diff_command(
    run_id: Annotated[str, typer.Argument(help="The run, as `dop status` and `dop report` name it")],
    runs_dir: Annotated[Path | None, typer.Option("--runs-dir", help="Directory containing run event journals (default: paths.runs of the policy)")] = None,
    repo: Annotated[Path, typer.Option("--repo", help="Repo the run's lane belongs to")] = Path("."),
    policy: Annotated[
        Path | None,
        typer.Option("--policy", help="policy.yaml that places runs and lanes (default: the one in effect)"),
    ] = None,
) -> None:
    """Print what a run has changed so far, as Markdown: a file list with line counts, then one diff
    block per file.

    An unfinished run shows its lane against the base it started from: commits, uncommitted and new
    files together. A landed run shows its landed commit, as does a run whose lane is gone. Exits 1
    with a message when there is neither. Only reads, so an agent may be working in the lane.
    """
    import yaml

    # the command line's helpers: imported here, as `dopflow.cli` imports this module
    from dopflow.cli import _default_runs_dir, _workspace_provider

    runs_dir = _default_runs_dir(runs_dir, repo=repo, policy=policy)
    try:
        heading, diff = run_diff(runs_dir, run_id, _workspace_provider(repo, policy))
    except (NothingToShow, OSError, RuntimeError, ValueError, yaml.YAMLError) as exc:
        typer.echo(_printable(str(exc)), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(render(heading, diff), nl=False)
