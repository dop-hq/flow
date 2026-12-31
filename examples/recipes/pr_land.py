"""Recipe: collect, classify, fetch and close pull requests in a dopflow wave.

Four subcommands work together without adding any forge or pull-request concept to the dopflow core
(ADR-0001 P4, P5):

- `collect`: queries open ready pull requests targeting `--base`, matches them against existing
  board tasks (via `pr:<nr>` label, or a task ID in the PR title or in a trailer line of its body;
  a mention never reopens a task that is done or in review; of several named tasks one without a
  `pr:` label comes first), lets the operator toggle which ones to
  include in a checkbox list, and marks/creates `ready` board tasks with label `pr:<nr>`. A task
  takes one pull request: any further one is reported as not queued.
- `classify`: reads `{{task.labels}}` (JSON list or comma-separated) and emits
  `{"classify.mode": "land-pr" | "build", "pr.number": "<nr>" | ""}` for a `type: switch` step.
- `fetch`: checks that PR `#<nr>` is open, not a draft and targets `--base` (exiting 75 on mismatch,
  and when the forge CLI cannot be started, fails or answers without readable JSON, or `git fetch`
  fails, for `park_on_exit: 75`), fetches `pull/<nr>/head`,
  checks that the fetched commit is the head the check saw, and merges it onto the unit lane
  (`--squash`: stages it uncommitted instead, and a conflict exits 75), emitting `pr.number`, `pr.head_sha`, `pr.base_ref`, `pr.url` and `pr.title`.
- `close`: checks that the remote PR still stands at the pinned `--head-sha` (exiting 75 if new
  commits were pushed while the wave ran, and when the forge CLI cannot be started or `pr view`
  answers without readable JSON) and closes it with a comment naming the wave and commit.
  `close --wave <id> --runs-dir <dir>` closes every pull request the wave's landed unit runs fetched,
  each at the head its unit run pinned, and leaves open, naming it, one that moved or that the
  forge would not close.

The forge CLI defaults to `gh` (override with `--forge-cmd` or `DOP_FORGE_CMD`).
"""

from __future__ import annotations

import argparse
import curses
import json
import os
import re
import shlex
import subprocess
import sys
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # `classify` and `fetch` run with a plain python3, without dopflow installed
    from dopflow.protocols import Task, TaskProvider, TaskSpec

PARK_EXIT = 75
_PR_LABEL_RE = re.compile(r"^pr:([1-9][0-9]*)$", re.IGNORECASE)
_CHECKLIST_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+(.+?)\s*$")
_TRAILER_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):(.+)$")
_FINISHED_STATUSES = ("done", "in_review")

CommandRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class PullRequest:
    """Normalized metadata of one open pull request returned by the forge CLI."""

    number: int
    title: str
    body: str
    url: str
    base_ref: str
    head_ref: str
    head_sha: str
    is_draft: bool
    state: str = "OPEN"
    author: str = ""
    labels: tuple[str, ...] = ()
    cross_repository: bool = False


@dataclass(frozen=True)
class Candidate:
    """One pull request paired with its matching board task, if any. `others` holds the further
    tasks the pull request names, one of which takes it when `task` cannot."""

    pr: PullRequest
    task: Task | None
    others: tuple[Task, ...] = ()


@dataclass(frozen=True)
class CollectResult:
    """Tasks updated or created by `apply_selection`, and the pull requests it did not queue, each
    with the reason."""

    updated: tuple[tuple[PullRequest, Task], ...]
    created: tuple[tuple[PullRequest, Task], ...]
    refused: tuple[tuple[PullRequest, str], ...] = ()


def _default_runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=str(cwd), capture_output=True, text=True, errors="replace", check=False)


def _run_checked(
    argv: Sequence[str],
    *,
    cwd: Path,
    runner: CommandRunner,
    label: str,
) -> str:
    proc = runner(argv, cwd)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise SystemExit(f"{label} failed ({proc.returncode}): {detail}")
    return proc.stdout.strip()


def _parse_pr(raw: dict[str, Any]) -> PullRequest:
    author_raw = raw.get("author")
    author = author_raw.get("login", "") if isinstance(author_raw, dict) else str(author_raw or "")
    labels_raw = raw.get("labels") or []
    labels = tuple(
        str(item["name"]) if isinstance(item, dict) and "name" in item else str(item)
        for item in labels_raw
    )
    return PullRequest(
        number=int(raw["number"]),
        title=str(raw.get("title") or "").strip(),
        body=str(raw.get("body") or ""),
        url=str(raw.get("url") or ""),
        base_ref=str(raw.get("baseRefName") or ""),
        head_ref=str(raw.get("headRefName") or ""),
        head_sha=str(raw.get("headRefOid") or ""),
        is_draft=bool(raw.get("isDraft", False)),
        state=str(raw.get("state") or "OPEN").upper(),
        author=author,
        labels=labels,
        cross_repository=bool(raw.get("isCrossRepository", False)),
    )


def list_open_prs(
    *,
    base: str,
    cwd: Path,
    forge_cmd: str = "gh",
    include_drafts: bool = False,
    runner: CommandRunner = _default_runner,
) -> list[PullRequest]:
    """List open pull requests targeting `base`, excluding drafts by default."""
    fields = "number,title,body,url,baseRefName,headRefName,headRefOid,isDraft,state,author,labels,isCrossRepository"
    argv = [
        *shlex.split(forge_cmd),
        "pr",
        "list",
        "--base",
        base,
        "--state",
        "open",
        "--limit",
        "100",
        "--json",
        fields,
    ]
    out = _run_checked(argv, cwd=cwd, runner=runner, label=f"{forge_cmd} pr list")
    raw_items = json.loads(out or "[]")
    prs = [_parse_pr(item) for item in raw_items]
    return prs if include_drafts else [pr for pr in prs if not pr.is_draft]


def untrusted_reason(pr: PullRequest, trusted_authors: Sequence[str]) -> str | None:
    """Why the pull request may not run in a lane, or None. The workflow runs its code with the
    operator's credentials, so a fork never may. Without `trusted_authors` every pull request from
    this repository may; with them only one by a listed author."""
    if pr.cross_repository:
        return f"PR #{pr.number} comes from a fork; only pull requests from this repository land"
    if not trusted_authors:
        return None
    if pr.author.lower() not in {a.lower() for a in trusted_authors}:
        return f"PR #{pr.number} is by {pr.author or 'an unknown author'}, not a trusted author ({', '.join(trusted_authors)})"
    return None


def pr_number_from_labels(labels: Sequence[str]) -> int | None:
    """Return the first PR number from a `pr:<nr>` label, or None."""
    for label in labels:
        match = _PR_LABEL_RE.match(label.strip())
        if match:
            return int(match.group(1))
    return None


def _trailer_ids(body: str) -> tuple[list[str], list[str]]:
    """The casefolded task IDs the body's trailer lines start with, without a leading `#`: those of
    `Task:` lines and those of other trailers, each in text order. A trailer line is an unindented
    `Key: value` whose value is one ID or a comma-separated list, optionally followed by `.`, ` (...`
    or `| ...`, so a sentence after a colon is none. An ID may carry backticks or `#`, and the first
    field of a `Dopflow:` trailer separates IDs by spaces too."""
    task_ids: list[str] = []
    other_ids: list[str] = []
    for line in body.splitlines():
        match = _TRAILER_RE.match(line.rstrip())
        if match is None:
            continue
        key = match.group(1).casefold()
        head = re.split(r"\||\s\(", match.group(2), maxsplit=1)[0].strip().rstrip(".")
        if key == "dopflow":
            head = ",".join(head.replace(",", " ").split())
        items = [item.split() for item in head.split(",") if item.strip()]
        if all(len(words) == 1 for words in items):
            found = task_ids if key == "task" else other_ids
            found.extend(words[0].strip("`").removeprefix("#").casefold() for words in items)
    return task_ids, other_ids


def _mentioned_tasks(pr: PullRequest, tasks: Sequence[Task]) -> list[Task]:
    """The tasks the pull request names: those of a `Task:` trailer, then those of the title in the
    order of its text, then those of other trailers."""
    in_title: list[tuple[int, Task]] = []
    for task in tasks:
        # `TASK-1` is not named by `TASK-10` or by its subtask `TASK-1.2`
        found = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(task.id)}(?![A-Za-z0-9_-]|\.[0-9])", pr.title, re.IGNORECASE)
        if found:
            in_title.append((found.start(), task))
    by_id = {task.id.casefold().removeprefix("#"): task for task in tasks}
    task_ids, other_ids = _trailer_ids(pr.body)
    named = [
        *(by_id[task_id] for task_id in task_ids if task_id in by_id),
        *(task for _, task in sorted(in_title, key=lambda hit: hit[0])),
        *(by_id[task_id] for task_id in other_ids if task_id in by_id),
    ]
    return list({task.id: task for task in named}.values())


def match_tasks_for_pr(pr: PullRequest, tasks: Sequence[Task]) -> list[Task]:
    """The board tasks that may stand for a pull request, the best one first. A task with the label
    `pr:<nr>` is the only one, in any status. Otherwise they are the tasks its title or a trailer
    line of its body names: first those neither done nor in review that carry no `pr:` label, then
    those of them that carry one, then finished ones that carry one. `apply_selection` refuses the
    pull request for a task that carries another one's label. A finished task without a `pr:` label
    never matches."""
    for task in tasks:
        if pr_number_from_labels(task.labels) == pr.number:
            return [task]
    for task in tasks:
        if any(pr_number_from_labels([label]) == pr.number for label in task.labels):
            return [task]

    def rank(task: Task) -> int:
        if task.status in _FINISHED_STATUSES:
            return 2
        return 0 if pr_number_from_labels(task.labels) is None else 1

    named = [
        task
        for task in _mentioned_tasks(pr, tasks)
        if task.status not in _FINISHED_STATUSES or pr_number_from_labels(task.labels) is not None
    ]
    return sorted(named, key=rank)


def match_task_for_pr(pr: PullRequest, tasks: Sequence[Task]) -> Task | None:
    """The best of `match_tasks_for_pr`, or None."""
    return next(iter(match_tasks_for_pr(pr, tasks)), None)


def candidate_for(pr: PullRequest, tasks: Sequence[Task]) -> Candidate:
    """Pair a pull request with the board tasks that may stand for it."""
    matches = match_tasks_for_pr(pr, tasks)
    return Candidate(pr=pr, task=matches[0] if matches else None, others=tuple(matches[1:]))


def _takes(task: Task, number: int) -> bool:
    """Whether the task takes pull request `number`: it carries its label, or it is unfinished and
    carries none."""
    queued = pr_number_from_labels(task.labels)
    return queued == number or (queued is None and task.status not in _FINISHED_STATUSES)


def extract_criteria(body: str) -> list[str]:
    """Extract Markdown checklist items (`- [ ] ...`) from a PR body as acceptance criteria."""
    criteria: list[str] = []
    for line in body.splitlines():
        match = _CHECKLIST_RE.match(line)
        if match:
            item = match.group(1).strip()
            if item:
                criteria.append(item)
    return criteria


def build_task_spec(
    pr: PullRequest, extra_labels: Sequence[str] = (), tier: str | None = None, untrusted_label: str = "untrusted"
) -> TaskSpec:
    """Build a `TaskSpec` for a pull request that has no board task yet. Its title, description and
    criteria come from the pull request, so it carries `untrusted_label` (none when empty), which
    the workflow's prompts can name."""
    from dopflow.protocols import TaskSpec
    header_lines = [
        f"Pull request: #{pr.number}" + (f" ({pr.url})" if pr.url else ""),
        f"Branch: `{pr.head_ref}` -> `{pr.base_ref}`" + (f" · Author: @{pr.author}" if pr.author else ""),
    ]
    body = pr.body.strip()
    description = "\n".join(header_lines) + (f"\n\n{body}" if body else "")
    labels = [f"pr:{pr.number}"]
    for label in (untrusted_label, *extra_labels):
        if label and label not in labels:
            labels.append(label)
    return TaskSpec(
        title=pr.title or f"Land PR #{pr.number}",
        description=description,
        criteria=extract_criteria(pr.body),
        status="ready",
        labels=labels,
        tier=tier,
    )


def _format_candidate(candidate: Candidate) -> str:
    pr = candidate.pr
    if candidate.task is not None:
        tag = f"[task: {candidate.task.id} ({candidate.task.status})]"
    else:
        tag = "[new task]"
    return f"#{pr.number:<4} {pr.title}  {tag}"


def _initial_selection(candidates: Sequence[Candidate]) -> list[bool]:
    return [
        c.task is not None
        and c.task.status == "ready"
        and pr_number_from_labels(c.task.labels) == c.pr.number
        for c in candidates
    ]


def _wrap_preview_lines(pr: PullRequest, width: int) -> list[str]:
    """Render wrapped metadata and body lines for the bottom preview panel."""
    wrap_width = max(20, width - 2)
    meta = f"#{pr.number}  {pr.head_ref} -> {pr.base_ref}"
    if pr.author:
        meta += f"  @{pr.author}"
    if pr.url:
        meta += f"  {pr.url}"
    lines = [meta]
    body = pr.body.strip()
    if not body:
        lines.append("(no description)")
        return lines
    lines.append("")
    for raw_line in body.splitlines():
        if not raw_line.strip():
            lines.append("")
        else:
            lines.extend(textwrap.wrap(raw_line, width=wrap_width, replace_whitespace=False))
    return lines


def select_candidates_curses(candidates: Sequence[Candidate], base: str) -> list[Candidate] | None:
    """Interactive curses checkbox picker with a toggleable bottom PR description panel."""
    selected = _initial_selection(candidates)

    def _run_ui(stdscr: curses.window) -> list[Candidate] | None:
        curses.curs_set(0)
        stdscr.keypad(True)
        idx = 0
        offset = 0
        show_preview = True
        preview_scroll = 0
        while True:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            max_w = max(1, width - 1)
            title = f"Select pull requests targeting {base} for the next wave"
            help_line = (
                "Up/Down (j/k): move | Space: toggle | a: all | p: preview | PgUp/PgDn (J/K): scroll | Enter: ok | q: cancel"
            )
            stdscr.addnstr(0, 0, title, max_w, curses.A_BOLD)
            stdscr.addnstr(1, 0, help_line, max_w, curses.A_DIM)

            preview_open = show_preview and height >= 12
            if preview_open:
                preview_rows = max(4, (height - 4) // 2)
                list_rows = max(1, height - 4 - preview_rows - 1)
            else:
                preview_rows = 0
                list_rows = max(1, height - 4)

            if idx < offset:
                offset = idx
            elif idx >= offset + list_rows:
                offset = idx - list_rows + 1

            for row in range(list_rows):
                pos = offset + row
                if pos >= len(candidates):
                    break
                mark = "[x]" if selected[pos] else "[ ]"
                line = f" {mark} {_format_candidate(candidates[pos])}"
                attr = curses.A_REVERSE if pos == idx else curses.A_NORMAL
                stdscr.addnstr(row + 3, 0, line, max_w, attr)

            if preview_open:
                sep_y = 3 + list_rows
                pr = candidates[idx].pr
                header = f"─ PR #{pr.number}: {pr.title} "
                sep_line = header + "─" * max(0, max_w - len(header))
                stdscr.addnstr(sep_y, 0, sep_line, max_w, curses.A_BOLD)
                preview_lines = _wrap_preview_lines(pr, width)
                max_scroll = max(0, len(preview_lines) - preview_rows)
                preview_scroll = min(preview_scroll, max_scroll)
                for row in range(preview_rows):
                    line_idx = preview_scroll + row
                    if line_idx >= len(preview_lines):
                        break
                    stdscr.addnstr(sep_y + 1 + row, 1, preview_lines[line_idx], max(1, max_w - 1))

            count = sum(1 for flag in selected if flag)
            preview_hint = "preview: on (p)" if show_preview else "preview: off (p)"
            status = f"{count}/{len(candidates)} selected  ·  {preview_hint}"
            if height > 3:
                stdscr.addnstr(height - 1, 0, status, max_w, curses.A_DIM)
            stdscr.refresh()

            key = stdscr.getch()
            if key in (ord("q"), 27):  # q or Esc
                return None
            if key in (curses.KEY_ENTER, 10, 13):
                return [c for c, flag in zip(candidates, selected, strict=True) if flag]
            if key in (curses.KEY_UP, ord("k")):
                idx = (idx - 1) % len(candidates)
                preview_scroll = 0
            elif key in (curses.KEY_DOWN, ord("j")):
                idx = (idx + 1) % len(candidates)
                preview_scroll = 0
            elif key == ord(" "):
                selected[idx] = not selected[idx]
            elif key == ord("a"):
                target = not all(selected)
                selected[:] = [target] * len(candidates)
            elif key == ord("p"):
                show_preview = not show_preview
            elif key in (curses.KEY_PPAGE, ord("K"), ord("u"), ord("[")):
                preview_scroll = max(0, preview_scroll - 3)
            elif key in (curses.KEY_NPAGE, ord("J"), ord("d"), ord("]")):
                preview_scroll += 3

    return curses.wrapper(_run_ui)


def select_candidates_plain(candidates: Sequence[Candidate], base: str) -> list[Candidate] | None:
    """Fallback checkbox prompt when curses is unavailable."""
    selected = _initial_selection(candidates)
    print(f"Pull requests targeting {base}:")
    while True:
        for i, (cand, flag) in enumerate(zip(candidates, selected, strict=True), start=1):
            mark = "[x]" if flag else "[ ]"
            print(f"  {i:>2}. {mark} {_format_candidate(cand)}")
        try:
            raw = input("Toggle numbers (e.g. 1 3), 'a' all/none, Enter to confirm, 'q' to cancel: ").strip()
        except EOFError:
            return None
        if raw.lower() == "q":
            return None
        if raw == "":
            return [c for c, flag in zip(candidates, selected, strict=True) if flag]
        if raw.lower() == "a":
            target = not all(selected)
            selected[:] = [target] * len(candidates)
            continue
        for token in re.split(r"[,\s]+", raw):
            if token.isdigit():
                pos = int(token) - 1
                if 0 <= pos < len(candidates):
                    selected[pos] = not selected[pos]


def apply_selection(
    selected: Sequence[Candidate],
    provider: TaskProvider,
    *,
    extra_labels: Sequence[str] = (),
    tier: str | None = None,
    untrusted_label: str = "untrusted",
) -> CollectResult:
    """Mark existing matched tasks as `ready` with `pr:<nr>` or create new tasks on the board. A
    task without a tier gets `tier`, which routes the agents that fix the pull request's findings.

    `classify` lands the pull request of a task's first `pr:<nr>` label, so a task that carries
    another one is left unchanged, as is a task that is done or in review without the label of this
    pull request. The pull request then goes to the next task it names that takes it, and is refused
    when none does. Of several selected pull requests for one task the lowest number is queued for
    it. The board is read again first, since it may have changed while the operator chose."""
    refused: list[tuple[PullRequest, str]] = []
    updated: list[tuple[PullRequest, Task]] = []
    created: list[tuple[PullRequest, Task]] = []
    if "can_sync" in provider.capabilities:
        provider.sync()
    for candidate in sorted(selected, key=lambda c: c.pr.number):
        pr = candidate.pr
        pr_label = f"pr:{pr.number}"
        if candidate.task is not None:
            # with the labels queued just before
            named = [provider.get_task(t.id) for t in (candidate.task, *candidate.others)]
            task = next((t for t in named if _takes(t, pr.number)), named[0])
            queued = pr_number_from_labels(task.labels)
            if queued is not None and queued != pr.number:
                reason = f"{task.id} already carries pr:{queued}; remove that label to queue #{pr.number}"
                refused.append((pr, reason))
                continue
            if queued is None and task.status in _FINISHED_STATUSES:
                refused.append((pr, f"{task.id} is {task.status}; a mention does not reopen it"))
                continue
            tier_label = f"tier:{tier}" if tier and task.tier is None else ""
            to_add = [lbl for lbl in (pr_label, *extra_labels, tier_label) if lbl and lbl not in task.labels]
            if to_add:
                provider.edit_labels(task.id, add=to_add, remove=[])
            if task.status != "ready":
                note = f"Queued for PR landing (PR #{pr.number}" + (f": {pr.url}" if pr.url else "") + ")"
                provider.set_status(task.id, "ready", note=note)
            refreshed = provider.get_task(task.id)
            updated.append((pr, refreshed))
        else:
            if "can_create" not in provider.capabilities:
                raise SystemExit(f"task provider {provider.name!r} cannot create tasks (missing can_create)")
            spec = build_task_spec(pr, extra_labels=extra_labels, tier=tier, untrusted_label=untrusted_label)
            res = provider.create_task(spec)
            created.append((pr, res.task))
    return CollectResult(updated=tuple(updated), created=tuple(created), refused=tuple(refused))


def classify_labels(raw_labels: str) -> dict[str, str]:
    """Return `classify.mode` and `pr.number` for a task's labels (JSON list or comma-separated)."""
    text = raw_labels.strip()
    labels: list[str]
    if not text:
        labels = []
    elif text.startswith("["):
        parsed = json.loads(text)
        labels = [str(item) for item in parsed] if isinstance(parsed, list) else []
    else:
        labels = [part.strip() for part in text.split(",") if part.strip()]
    number = pr_number_from_labels(labels)
    if number is not None:
        return {"classify.mode": "land-pr", "pr.number": str(number)}
    return {"classify.mode": "build", "pr.number": ""}


def _run_forge(
    args: Sequence[str],
    *,
    label: str,
    forge_cmd: str,
    cwd: Path,
    runner: CommandRunner,
    undecodable: str = "answered with undecodable output",
) -> tuple[subprocess.CompletedProcess[str] | None, str]:
    """Run the forge CLI with `args`; returns `(process, "")`, or `(None, message)` when it cannot
    be started or its output cannot be decoded."""
    try:
        return runner([*shlex.split(forge_cmd), *args], cwd), ""
    except UnicodeDecodeError as exc:
        return None, f"{label} {undecodable}: {exc}"
    except (OSError, ValueError) as exc:  # not installed, not executable or an unbalanced quote
        return None, f"{label} could not be started: {exc}"


def _view_pr[T](
    ref: int | str,
    *,
    fields: str,
    parse: Callable[[Any], T],
    forge_cmd: str,
    cwd: Path,
    runner: CommandRunner,
) -> tuple[int, T | None, str]:
    """`pr view` of `ref` (a number or a branch), its JSON answer read by `parse`.

    Returns `(0, parsed, "")`, or `(exit_code, None, message)`: the forge CLI's own exit code when it
    fails, and `PARK_EXIT` when it cannot be started or answers without JSON that `parse` can read.
    """
    name = f"#{ref}" if isinstance(ref, int) else ref
    label = f"{forge_cmd} pr view {name}"
    unreadable = "answered without readable JSON"
    proc, fault = _run_forge(
        ["pr", "view", str(ref), "--json", fields],
        label=label,
        forge_cmd=forge_cmd,
        cwd=cwd,
        runner=runner,
        undecodable=unreadable,
    )
    if proc is None:
        return PARK_EXIT, None, fault
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return proc.returncode, None, f"{label} failed: {detail}"
    try:
        return 0, parse(json.loads(proc.stdout)), ""
    except (AttributeError, KeyError, TypeError, ValueError):
        return PARK_EXIT, None, f"{label} {unreadable}: {proc.stdout.strip()[:200]!r}"


def _json_object(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TypeError("not a JSON object")
    return raw


def fetch_pr(
    *,
    pr_number: int,
    base: str,
    remote: str,
    cwd: Path,
    forge_cmd: str = "gh",
    squash: bool = False,
    trusted_authors: Sequence[str] = (),
    runner: CommandRunner = _default_runner,
) -> tuple[int, dict[str, str] | None, str]:
    """Validate and merge PR `#pr_number` onto the current lane.

    Returns `(exit_code, outputs_or_none, message)`. A `pr view` that cannot be started, fails or
    answers without readable JSON, a failed `git fetch` and the
    pre-check failures (draft, closed, base branch mismatch, a fork, an author outside
    `trusted_authors` when they are given, a head that moved between the check and the fetch) return
    exit code 75 (`park_on_exit`): no change to the code repairs them. Without `squash` a merge
    conflict returns git's non-zero code and names the conflicting files, so the workflow's
    `on_fail: {call: resolve}` edge handles it. With `squash` the pull request's change is staged
    uncommitted, for the workflow's own commit step, and a conflict resets the lane and returns 75:
    the pull request needs a rebase onto the base.
    """
    fields = "number,state,isDraft,baseRefName,headRefName,headRefOid,title,url,body,author,isCrossRepository"
    _, pr, fault = _view_pr(pr_number, fields=fields, parse=_parse_pr, forge_cmd=forge_cmd, cwd=cwd, runner=runner)
    if pr is None:
        return PARK_EXIT, None, fault
    if pr.state != "OPEN":
        return PARK_EXIT, None, f"PR #{pr.number} is {pr.state}, not OPEN"
    if pr.is_draft:
        return PARK_EXIT, None, f"PR #{pr.number} is still a draft"
    if (reason := untrusted_reason(pr, trusted_authors)) is not None:
        return PARK_EXIT, None, reason
    if pr.base_ref != base:
        return (
            PARK_EXIT,
            None,
            f"PR #{pr.number} targets {pr.base_ref!r}, but the wave targets {base!r}",
        )
    fetch_proc = runner(["git", "fetch", remote, f"pull/{pr.number}/head"], cwd)
    if fetch_proc.returncode != 0:
        detail = (fetch_proc.stderr or fetch_proc.stdout).strip()
        return PARK_EXIT, None, f"git fetch PR #{pr.number} failed: {detail}"
    fetched = runner(["git", "rev-parse", "FETCH_HEAD"], cwd).stdout.strip()
    if pr.head_sha and fetched != pr.head_sha:
        return (
            PARK_EXIT,
            None,
            f"PR #{pr.number} moved from {pr.head_sha[:12]} to {fetched[:12]} while it was fetched",
        )
    if squash:
        squash_proc = runner(["git", "merge", "--squash", "FETCH_HEAD"], cwd)
        if squash_proc.returncode != 0:
            detail = (squash_proc.stderr or squash_proc.stdout).strip()
            runner(["git", "reset", "-q", "--merge"], cwd)
            return PARK_EXIT, None, f"PR #{pr.number} conflicts with {base}; rebase it onto {base}: {detail}"
        return 0, _fetch_outputs(pr), ""
    merge_proc = runner(
        ["git", "merge", "--no-ff", "--no-edit", "-m", f"Fetch PR #{pr.number}: {pr.title}", "FETCH_HEAD"],
        cwd,
    )
    if merge_proc.returncode != 0:
        detail = (merge_proc.stdout + merge_proc.stderr).strip()
        unmerged = runner(["git", "-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U"], cwd)
        if files := unmerged.stdout.strip():
            # the list comes last: a long error is cut from the front
            detail = f"{detail}\nPR #{pr.number} does not merge onto the lane. Conflicting files:\n{files}"
        return merge_proc.returncode, None, detail
    return 0, _fetch_outputs(pr), ""


def _fetch_outputs(pr: PullRequest) -> dict[str, str]:
    return {
        "pr.number": str(pr.number),
        "pr.head_sha": pr.head_sha,
        "pr.base_ref": pr.base_ref,
        "pr.url": pr.url,
        "pr.title": pr.title,
    }


def close_pr(
    *,
    pr_number: int,
    head_sha: str,
    wave_id: str,
    commit: str,
    cwd: Path,
    forge_cmd: str = "gh",
    reference: str = "",
    delete_branch: bool = False,
    remote: str = "origin",
    runner: CommandRunner = _default_runner,
) -> tuple[int, str]:
    """Close PR `#pr_number` after the wave lands, unless its remote head moved. `reference` (such
    as the wave's own pull request) goes into the closing comment; `delete_branch` then deletes the
    pull request's branch on `remote` when it lives in the same repository (the forge keeps its
    commits reachable as `pull/<nr>/head`), and never a local branch.

    Returns `(exit_code, message)`: the forge CLI's own exit code when it fails, and 75 when the head
    moved, the forge CLI cannot be started or `pr view` answers without readable JSON."""
    fields = "state,headRefOid,headRefName,isCrossRepository"
    rc, data, fault = _view_pr(
        pr_number, fields=fields, parse=_json_object, forge_cmd=forge_cmd, cwd=cwd, runner=runner
    )
    if data is None:
        return rc, fault
    state = str(data.get("state") or "").upper()
    if state in {"MERGED", "CLOSED"}:
        return 0, f"PR #{pr_number} is already {state}"
    current_sha = str(data.get("headRefOid") or "")
    if head_sha and current_sha != head_sha:
        return (
            PARK_EXIT,
            f"PR #{pr_number} moved from {head_sha[:12]} to {current_sha[:12]}; refusing to close",
        )
    ref = f" ({commit[:12]})" if commit else ""
    comment = f"Landed in dopflow wave `{wave_id}`{ref}" + (f": {reference}" if reference else "") + "."
    close_proc, fault = _run_forge(
        ["pr", "close", str(pr_number), "--comment", comment],
        label=f"{forge_cmd} pr close #{pr_number}",
        forge_cmd=forge_cmd,
        cwd=cwd,
        runner=runner,
    )
    if close_proc is None:
        return PARK_EXIT, fault
    if close_proc.returncode != 0:
        detail = (close_proc.stderr or close_proc.stdout).strip()
        return close_proc.returncode, f"{forge_cmd} pr close #{pr_number} failed: {detail}"
    branch = str(data.get("headRefName") or "")
    if not delete_branch or not branch:
        return 0, f"Closed PR #{pr_number}"
    if data.get("isCrossRepository"):
        return 0, f"Closed PR #{pr_number}; kept its branch {branch}, which lives in a fork"
    failed = f"Closed PR #{pr_number}; deleting its branch {branch} failed"
    try:
        delete_proc = runner(["git", "push", "-q", remote, "--delete", branch], cwd)
    except UnicodeDecodeError as exc:
        msg = (
            f"Closed PR #{pr_number}; whether its branch {branch} was deleted is unknown: "
            f"git push answered with undecodable output: {exc}"
        )
        return 0, msg
    except OSError as exc:
        return 0, f"{failed}: git push could not be started: {exc}"
    if delete_proc.returncode != 0:
        detail = (delete_proc.stderr or delete_proc.stdout).strip()
        return 0, f"{failed}: {detail}"
    return 0, f"Closed PR #{pr_number} and deleted its branch {branch}"


def landed_pull_requests(runs_dir: Path, wave_id: str) -> list[tuple[int, str, str]]:
    """The pull requests the wave's landed unit runs fetched, as `(number, pinned head, run id)`,
    read from the wave journal and each landed unit run's `pr.number` and `pr.head_sha` outputs."""
    from dopflow.journal import EventJournal, UnitRunEndedEvent
    found: list[tuple[int, str, str]] = []
    for ev in EventJournal(runs_dir / wave_id).read_events():
        if not isinstance(ev, UnitRunEndedEvent) or ev.run_id is None or not (ev.landed or ev.landed_tasks):
            continue
        outputs = EventJournal(runs_dir / ev.run_id).reconstruct().outputs
        number = str(outputs.get("pr.number") or "").strip()
        if number.isdigit() and all(n != int(number) for n, _, _ in found):
            found.append((int(number), str(outputs.get("pr.head_sha") or ""), ev.run_id))
    return found


def _cmd_close(args: argparse.Namespace, runner: CommandRunner) -> int:
    reference = args.reference
    if args.reference_branch:
        # without a readable answer the comment keeps `--reference`
        _, data, _ = _view_pr(
            args.reference_branch,
            fields="url",
            parse=_json_object,
            forge_cmd=args.forge_cmd,
            cwd=Path(args.repo),
            runner=runner,
        )
        if data is not None:
            reference = str(data.get("url") or "") or reference
    if args.wave and args.pr is None:
        prs = landed_pull_requests(Path(args.runs_dir), args.wave)
        if not prs:
            print(f"wave {args.wave} landed no pull request")
        for number, head_sha, run_id in prs:
            rc, msg = close_pr(
                pr_number=number,
                head_sha=head_sha,
                wave_id=args.wave,
                commit="",
                cwd=Path(args.repo),
                forge_cmd=args.forge_cmd,
                reference=reference,
                delete_branch=args.delete_branch,
                remote=args.remote,
                runner=runner,
            )
            # a pull request that moved, or that the forge would not close, stays open and is named:
            # the wave itself has landed, so one of them fails nothing
            print(f"{msg} (run {run_id})" if rc == 0 else f"left open: {msg} (run {run_id})")
        return 0
    if args.pr is None:
        raise SystemExit("close needs --pr, or --wave with --runs-dir")
    rc, msg = close_pr(
        pr_number=args.pr,
        head_sha=args.head_sha,
        wave_id=args.wave,
        commit=args.commit,
        cwd=Path(args.repo),
        forge_cmd=args.forge_cmd,
        reference=reference,
        delete_branch=args.delete_branch,
        remote=args.remote,
        runner=runner,
    )
    print(msg, file=sys.stderr if rc != 0 else sys.stdout)
    return rc


def _cmd_collect(args: argparse.Namespace, runner: CommandRunner) -> int:
    from dopflow.plugins import build_task_provider
    from dopflow.schema import load_workflow
    workflow_path = Path(args.workflow).resolve()
    repo = Path(args.repo).resolve()
    wf = load_workflow(workflow_path)
    tasks_path = Path(args.tasks).resolve() if args.tasks else None
    provider = build_task_provider(wf, workflow_path=workflow_path, tasks_path=tasks_path, repo=repo)
    if provider is None:
        raise SystemExit(
            f"no task board found for {workflow_path} (provider: {wf.tasks.provider}); "
            "pass --tasks <path> (for example --tasks examples/tasks.yaml) or use a workflow with an existing board"
        )

    prs = list_open_prs(
        base=args.base,
        cwd=repo,
        forge_cmd=args.forge_cmd,
        include_drafts=args.include_drafts,
        runner=runner,
    )
    if not prs:
        print(f"No open ready pull requests targeting {args.base}.")
        return 0

    trusted = args.trusted_author or []
    for pr in prs:
        if (reason := untrusted_reason(pr, trusted)) is not None:
            print(f"skipped: {reason}", file=sys.stderr)
    prs = [pr for pr in prs if untrusted_reason(pr, trusted) is None]
    if not prs:
        print(f"No open ready pull requests targeting {args.base} may run in a lane.")
        return 0

    tasks = [t for t in provider.list_tasks() if set(args.match_label) <= set(t.labels)]
    candidates = [candidate_for(pr, tasks) for pr in prs]

    chosen: list[Candidate] | None
    if args.all:
        chosen = candidates
    elif args.select:
        wanted = {int(tok.strip()) for tok in args.select.split(",") if tok.strip()}
        chosen = [c for c in candidates if c.pr.number in wanted]
    elif sys.stdin.isatty() and sys.stdout.isatty():
        try:
            chosen = select_candidates_curses(candidates, args.base)
        except curses.error:
            chosen = select_candidates_plain(candidates, args.base)
    elif args.no_tty == "skip":
        print("Warning: non-interactive terminal; skipping PR collection.", file=sys.stderr)
        return 0
    elif args.no_tty == "fail":
        print("Interactive PR selection requires a terminal (cannot run detached).", file=sys.stderr)
        return 1
    else:
        chosen = select_candidates_plain(candidates, args.base)

    if chosen is None:
        print("Cancelled.")
        return 1
    if not chosen:
        print("No pull requests selected.")
        return 0

    result = apply_selection(
        chosen, provider, extra_labels=args.label or [], tier=args.tier or None, untrusted_label=args.untrusted_label
    )
    # a board that commits its writes (backlog-md `commit: true`) commits these too
    commit_writes = getattr(provider, "commit_writes", None)
    if commit_writes is not None:
        commit_writes("Queue pull requests for PR landing")
    for pr, task in result.updated:
        print(f"  ready   {task.id}  <- PR #{pr.number}: {pr.title}")
    for pr, task in result.created:
        print(f"  created {task.id}  <- PR #{pr.number}: {pr.title}")
    for pr, reason in result.refused:
        print(f"not queued: PR #{pr.number}: {reason}", file=sys.stderr)
    print(f"\nStart the wave with: dop run {args.workflow} --base-ref {args.base}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    default_forge = os.environ.get("DOP_FORGE_CMD", "gh")
    parser = argparse.ArgumentParser(description="Collect, classify, fetch and close PRs in a dopflow wave.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_collect = sub.add_parser("collect", help="Interactively pick open PRs and queue them as ready tasks.")
    p_collect.add_argument("--workflow", required=True, help="Path to workflow.yaml")
    p_collect.add_argument("--base", default="main", help="Target branch of the wave (default: main)")
    p_collect.add_argument("--tasks", default=None, help="Override path to the tasks file or board")
    p_collect.add_argument("--repo", default=".", help="Repository root (default: .)")
    p_collect.add_argument("--forge-cmd", default=default_forge, help="Forge CLI (default: gh or $DOP_FORGE_CMD)")
    p_collect.add_argument("--label", action="append", default=[], help="Extra label to add to queued tasks")
    p_collect.add_argument(
        "--match-label",
        action="append",
        default=[],
        help="Match a PR only to tasks with this label, for a board shared by several repos (repeatable; default: every task)",
    )
    p_collect.add_argument(
        "--trusted-author",
        action="append",
        default=[],
        help="Only PRs from this repository by this author (repeatable; none given: every author; forks: never)",
    )
    p_collect.add_argument(
        "--untrusted-label",
        default="untrusted",
        help="Label of a task created from a PR's text (default: untrusted; '' for none)",
    )
    p_collect.add_argument(
        "--tier", default="standard", help="Tier of a queued task that has none (default: standard; '' for none)"
    )
    p_collect.add_argument("--select", default=None, help="Comma-separated PR numbers (skip interactive UI)")
    p_collect.add_argument("--all", action="store_true", help="Select all matching open PRs without prompting")
    p_collect.add_argument("--include-drafts", action="store_true", help="Include draft pull requests")
    p_collect.add_argument(
        "--no-tty",
        choices=("prompt", "skip", "fail"),
        default="prompt",
        help="What to do without a terminal (default: prompt; use skip or fail in interactive workflow steps)",
    )

    p_classify = sub.add_parser("classify", help="Emit classify.mode and pr.number from task labels.")
    p_classify.add_argument("labels", nargs="?", default="[]", help="JSON list or comma-separated task labels")

    p_fetch = sub.add_parser("fetch", help="Validate and merge PR #<pr> onto the unit lane.")
    p_fetch.add_argument("--pr", type=int, required=True, help="Pull request number")
    p_fetch.add_argument("--base", required=True, help="Expected target branch (e.g. main)")
    p_fetch.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    p_fetch.add_argument("--repo", default=".", help="Lane worktree path (default: .)")
    p_fetch.add_argument("--forge-cmd", default=default_forge, help="Forge CLI (default: gh or $DOP_FORGE_CMD)")
    p_fetch.add_argument(
        "--trusted-author",
        action="append",
        default=[],
        help="Only PRs from this repository by this author (repeatable; none given: every author; forks: never)",
    )
    p_fetch.add_argument(
        "--squash",
        action="store_true",
        help="Stage the PR's change uncommitted for the workflow's commit step (a conflict exits 75)",
    )

    p_close = sub.add_parser(
        "close", help="Close PR #<pr>, or every PR a wave landed, if its remote head still matches the pinned one."
    )
    p_close.add_argument("--pr", type=int, default=None, help="Pull request number (without it: every PR --wave landed)")
    p_close.add_argument("--head-sha", default="", help="Pinned PR head SHA from fetch")
    p_close.add_argument("--wave", required=True, help="Wave run ID")
    p_close.add_argument("--runs-dir", default=".dopflow/runs", help="Runs directory (default: .dopflow/runs)")
    p_close.add_argument("--reference", default="", help="Text the closing comment names, such as the wave's PR URL")
    p_close.add_argument(
        "--reference-branch", default="", help="Name the URL of the PR opened from this branch in the closing comment"
    )
    p_close.add_argument(
        "--delete-branch", action="store_true", help="Delete the closed PR's branch on --remote (same-repository PRs only)"
    )
    p_close.add_argument("--remote", default="origin", help="Git remote of the PR branches (default: origin)")
    p_close.add_argument("--commit", default="", help="Landed commit SHA on the base branch")
    p_close.add_argument("--repo", default=".", help="Repository path (default: .)")
    p_close.add_argument("--forge-cmd", default=default_forge, help="Forge CLI (default: gh or $DOP_FORGE_CMD)")

    return parser


def main(argv: Sequence[str] | None = None, *, runner: CommandRunner = _default_runner) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "collect":
        return _cmd_collect(args, runner)
    if args.cmd == "classify":
        print(json.dumps(classify_labels(args.labels)))
        return 0
    if args.cmd == "fetch":
        rc, outputs, msg = fetch_pr(
            pr_number=args.pr,
            base=args.base,
            remote=args.remote,
            cwd=Path(args.repo),
            forge_cmd=args.forge_cmd,
            squash=args.squash,
            trusted_authors=args.trusted_author,
            runner=runner,
        )
        if msg:
            print(msg, file=sys.stderr)
        if outputs is not None:
            print(json.dumps(outputs))
        return rc
    if args.cmd == "close":
        return _cmd_close(args, runner)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
