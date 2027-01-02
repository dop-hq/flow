"""Backlog.md TaskProvider: reads the board's task files directly, writes through the `backlog` CLI."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from dopflow.plugin import (
    CanonicalStatus,
    ChecklistItem,
    CommitScope,
    CreatedTask,
    DoneTasks,
    StatusRule,
    Task,
    TaskSpec,
    verifier_of,
)

if TYPE_CHECKING:
    from dopflow.plugin import TaskProviderWorkflow

BacklogCommand = Callable[[Sequence[str], Path], str]
"""Runs `backlog <args>` in the board root and returns stdout (raises on failure)."""


log = logging.getLogger(__name__)


class BacklogError(RuntimeError):
    pass


class AssignmentChangedError(BacklogError):
    """The board assigned or moved a task since dopflow read it, so dopflow leaves it alone."""


_UNREADABLE = (OSError, ValueError, TypeError, yaml.YAMLError)
"""What reading and parsing a board file raises."""


_FAST_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _load_yaml(text: str) -> Any:
    """`yaml.safe_load`, through libyaml where PyYAML has it: a board holds hundreds of files."""
    try:
        return yaml.load(text, Loader=_FAST_LOADER)
    except yaml.YAMLError:
        return yaml.safe_load(text)  # the pure parser decides, and words the error


_TAKE_OVER = re.compile(r"--take-over (\w+)")
"""The revision Backlog.md names when it guards an existing assignment against `-a`."""

_UNMET_REFUSAL = "use --force to finish"
"""How Backlog.md refuses a final status while a criterion or definition-of-done item is unchecked."""

_AUTHOR_OPTIONS = ("--author", "--comment-author")
"""The option that names a comment's author: Backlog.md 2.1 has the first, earlier versions the second."""


def _holders(task: Task) -> set[str]:
    """The assignees of `task` without the leading `@`, which a board file may leave out."""
    return {str(h).removeprefix("@") for h in task.meta.get("assignees") or []}


def _takeover_note(note: str | None, holders: list[str], owner: str) -> str | None:
    """`note` plus a line naming the holders `owner` takes the task over from; `note` unchanged when
    nobody else holds it."""
    previous = [h for h in holders if h.removeprefix("@") != owner.removeprefix("@")]
    if not previous:
        return note
    line = f"{owner} took the task over from {', '.join(previous)}."
    return f"{note}\n{line}" if note else line


def default_backlog_command(args: Sequence[str], cwd: Path) -> str:
    # backlog.md honours BACKLOG_CWD over the working directory; pin it to *this* board so an
    # inherited value (e.g. a shell profile pointing at another project) can't redirect writes.
    env = {**os.environ, "BACKLOG_CWD": str(cwd)}
    proc = subprocess.run(
        ["backlog", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        start_new_session=True,  # a Ctrl-C in the terminal must not break off a running command
    )
    if proc.returncode != 0:
        raise BacklogError(f"backlog {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


DEFAULT_STATUS_MAP: dict[str, str] = {
    "todo": "To Do",
    "ready": "Ready",
    "in_progress": "In Progress",
    "in_review": "In Review",
    "done": "Done",
}
"""Canonical status -> Backlog.md status (overridable via `workflow.yaml` `tasks.options.status_map`).

A board status no entry names reads as `todo`. `blocked` has no default: a board reads `blocked`
from a mapped status or from `tasks.blocked_label`."""

_NAMED_TASKS = 3  # tasks a commit subject names
_LOCK_ATTEMPTS = 10
_LOCK_WAIT_S = 0.5

_TIER_LINE = re.compile(r"^\s*Tier:\s*([A-Za-z_-]+)", re.MULTILINE | re.IGNORECASE)
_CHECK = re.compile(r"^- \[([ xX])\] #(\d+) (.*)$")
_BACKTICK = re.compile(r"`([^`\n]+)`")
_PATH = re.compile(r"^(?:[\w.@{},*-]+/)+(?:[\w.@{},*-]+\.[A-Za-z0-9]+|\*+|[\w.@-]+/)$|^[\w.-]+\.[A-Za-z0-9]+$")
_ROOT_FILE = re.compile(
    r"^(?:package\.json|pnpm-[\w.-]+|tsconfig[\w.-]*\.json|pyproject\.toml|[A-Z]+\.md|\.[\w.-]+)$"
)
_KIND_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:\d+\.\s*)?(rewrite|edit|create)\s*:\s*(.*)$", re.IGNORECASE)


def normalize_path(raw: str, *, declared: bool = False) -> str | None:
    """A backticked token -> a repo path (globs/directories end in `/*`), or None.

    A bare root-level file name counts only when it is a well-known root file, or when `declared`
    (the token sits on an explicit `rewrite:`/`edit:`/`create:` line); in prose it is too often a
    module or file name without its directory."""
    s = raw.strip()
    s = s.removeprefix("./")
    s = re.sub(r"[#:]\d[\d,:#L-]*$", "", s)
    s = s.removesuffix("()")
    if not s or re.search(r"\s|^https?:|^[@~/]|\.\.|=", s):
        return None
    if not _PATH.match(s):
        return None
    if "/" not in s and not declared and not _ROOT_FILE.match(s):
        return None
    if "*" in s or "{" in s:
        s = re.sub(r"/[^/]*[*{][^/]*(?:/.*)?$", "/*", s)
    elif s.endswith("/"):
        s += "*"
    elif not re.search(r"\.[A-Za-z0-9]+$", s):
        return None
    if s.startswith("*"):
        return None
    return s


def plan_paths(plan: str) -> list[str]:
    """Paths of an implementation plan: from `rewrite:`/`edit:`/`create:` lines if any, else all backticks."""
    kinded: list[str] = []
    for line in plan.splitlines():
        m = _KIND_LINE.match(line)
        if m:
            for tok in _BACKTICK.findall(m.group(2)):
                p = normalize_path(tok, declared=True)
                if p and p not in kinded:
                    kinded.append(p)
    if kinded:
        return kinded
    out: list[str] = []
    for tok in _BACKTICK.findall(plan):
        p = normalize_path(tok)
        if p and p not in out:
            out.append(p)
    return out


# Backlog.md writes each marker on a line of its own, and refuses a section's own marker line in its
# text; a marker line with anything around it but blanks at its end is text. A control character counts
# as anything: Backlog.md lets it pass, so a note could end its section with it
_BLANKS = " \t\r"
_BEGIN = re.compile(r"<!-- (SECTION:[A-Z_]+|AC|DOD|COMMENTS):BEGIN -->")


def _sections(body: str) -> tuple[dict[str, str], str]:
    """The text of each marked section of a task file's `body` by name, the first one of a name, and
    the lines outside every section. Sections are read in order, so a marker inside a section, such
    as in a note, a description or a comment, opens and ends nothing."""
    lines = body.split("\n")
    found: dict[str, str] = {}
    outside: list[str] = []
    at = 0
    while at < len(lines):
        if begin := _BEGIN.fullmatch(lines[at].rstrip(_BLANKS)):
            name = begin.group(1)
            end_marker = f"<!-- {name}:END -->"
            end = next((i for i in range(at + 1, len(lines)) if lines[i].rstrip(_BLANKS) == end_marker), None)
            if end is not None:
                found.setdefault(name, "\n".join(lines[at + 1 : end]))
                at = end + 1
                continue
        outside.append(lines[at])
        at += 1
    return found, "\n".join(outside)


def _checklist(text: str | None) -> list[tuple[int, str, bool]]:
    out: list[tuple[int, str, bool]] = []
    for line in (text or "").splitlines():
        m = _CHECK.match(line.strip())
        if m:
            out.append((int(m.group(2)), m.group(3).strip(), m.group(1) != " "))
    return out


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value if v is not None and str(v) != ""]
    return [str(value)] if str(value) else []


StatusEntry = str | list[str]


def _listed(entry: StatusEntry) -> list[str]:
    return [entry] if isinstance(entry, str) else list(entry)


def read_status_map(status_map: Mapping[str, StatusEntry] | None) -> dict[str, list[str]]:
    """Canonical status -> every board status read as it. A default entry gives up a board status
    (case-insensitive) that an entry of `status_map` names."""
    named = {b.lower() for entry in (status_map or {}).values() for b in _listed(entry)}
    out: dict[str, list[str]] = {}
    for canonical, board in DEFAULT_STATUS_MAP.items():
        if canonical not in (status_map or {}) and board.lower() not in named:
            out[canonical] = [board]
    for canonical, entry in (status_map or {}).items():
        out[canonical] = _listed(entry)
    return out


def write_status_map(status_map: Mapping[str, StatusEntry] | None) -> dict[str, str]:
    """Canonical status -> the board status a write sets (the first one an entry lists)."""
    out = dict(DEFAULT_STATUS_MAP)
    for canonical, entry in (status_map or {}).items():
        listed = _listed(entry)
        if listed:
            out[canonical] = listed[0]
    return out


def parse_task_file(
    text: str,
    *,
    rules: StatusRule,
    status_map: Mapping[str, StatusEntry] | None = None,
) -> Task:
    """Parse one Backlog.md task file into a canonical `Task`; `rules` derives its canonical status."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0] != "---":
        raise ValueError("no front matter (file does not start with ---)")
    try:
        close = lines.index("---", 1)
    except ValueError as exc:
        raise ValueError("front matter has no closing ---") from exc
    front = _load_yaml("\n".join(lines[1:close])) or {}
    if not isinstance(front, dict):
        raise TypeError("front matter is not a mapping")
    if not front.get("id"):
        raise ValueError("front matter lacks `id:`")
    if not front.get("status"):
        raise ValueError("front matter lacks `status:`")
    sections, outside = _sections("\n".join(lines[close + 1 :]))

    description = sections.get("SECTION:DESCRIPTION")
    if description is None:
        m = re.search(r"^## Description\s*\n(.*?)(?=^## |\Z)", outside, re.MULTILINE | re.DOTALL)
        description = m.group(1) if m else ""
    plan = sections.get("SECTION:PLAN", "").strip()
    notes = sections.get("SECTION:NOTES", "").strip()
    ac = _checklist(sections.get("AC"))
    dod = _checklist(sections.get("DOD"))

    raw_status = str(front["status"])
    labels = _as_list(front.get("labels"))
    canonical = rules.canonical_status(raw_status, labels, read_status_map(status_map))

    tier = next((lab.split(":", 1)[1] for lab in labels if lab.lower().startswith("tier:")), None)
    if tier is None and plan:
        tm = _TIER_LINE.search(plan)
        tier = tm.group(1).lower() if tm else None

    return Task(
        id=str(front["id"]),
        title=str(front.get("title") or ""),
        description=description.strip(),
        status=canonical,
        kind=str(front.get("type") or "task"),
        tier=tier,
        parent_id=str(front["parent_task_id"]) if front.get("parent_task_id") else None,
        dependencies=_as_list(front.get("dependencies")),
        labels=labels,
        paths=plan_paths(plan),
        criteria=[ChecklistItem(number=i, text=t, checked=c, verifier=verifier_of(t)) for i, t, c in ac],
        dod=[ChecklistItem(number=i, text=t, checked=c, verifier=verifier_of(t)) for i, t, c in dod],
        runs=_as_list(front.get("runs")),
        meta={
            "status_raw": raw_status,
            "milestone": front.get("milestone"),
            "priority": front.get("priority"),
            "assignees": _as_list(front.get("assignee")),
            "plan": plan,
            "notes": notes,
            "references": _as_list(front.get("references")),
        },
    )


def _board_config(root: Path, board_dir: Path) -> dict[str, Any]:
    """The board's config, empty without one. A `backlog.config.yml` in `root` wins over the `config.yml`
    in `board_dir`, as in the `backlog` CLI.

    Raises:
        BacklogError: the config cannot be read, so the board's tasks cannot be told from other files.
    """
    path = next((p for p in (root / "backlog.config.yml", board_dir / "config.yml") if p.is_file()), None)
    if path is None:
        return {}
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(config, dict):
            raise TypeError("the config is not a mapping")
    except _UNREADABLE as exc:
        raise BacklogError(f"cannot read the board config {path}: {exc}") from exc
    return config


def _list_folder(folder: Path) -> None:
    """Raise when `folder` cannot be listed: `glob` finds nothing in such a folder and says so to
    nobody. A folder that is not there holds nothing."""
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        os.listdir(folder)


def find_backlog_dir(root: Path) -> Path:
    """`<root>/.backlog`, `<root>/backlog` or `<root>` itself — whichever holds `tasks/` or `config.yml`."""
    for cand in (root / ".backlog", root / "backlog", root):
        if (cand / "tasks").is_dir() or (cand / "config.yml").is_file():
            return cand
    raise FileNotFoundError(f"no Backlog.md board under {root} (.backlog/tasks or config.yml)")


class BacklogMdOptions(BaseModel):
    """backlog-md's `tasks.options` in workflow.yaml."""

    model_config = ConfigDict(extra="forbid")

    board: Path | None = None
    """The Backlog.md root; a relative path resolves against the workflow file."""
    status_map: dict[CanonicalStatus, StatusEntry] = Field(default_factory=dict)
    """Canonical status -> one board status or a list of them, over `DEFAULT_STATUS_MAP`."""

    @model_validator(mode="after")
    def _one_entry_per_board_status(self) -> BacklogMdOptions:
        owner: dict[str, str] = {}
        for canonical, entry in self.status_map.items():
            if not _listed(entry):
                raise ValueError(f"status_map.{canonical} names no board status")
            for board in _listed(entry):
                other = owner.setdefault(board.lower(), canonical)
                if other != canonical:
                    raise ValueError(
                        f"status_map.{other} and status_map.{canonical} both name the board status {board!r}"
                    )
        return self
    check_criteria: bool = True
    """Check met acceptance criteria and definition-of-done items on the board."""
    commit: bool | Literal["wave"] = False
    """Commit the task files a run wrote (`true`: every run; `wave`: once when a wave ends, or when a standalone run ends)."""


class BacklogMdProvider:
    """`TaskProvider` over a Backlog.md board."""

    name = "backlog-md"
    contract_version = "4.18"  # dopflow.plugin contract this adapter is built against
    options_model: ClassVar[type[BaseModel]] = BacklogMdOptions

    @classmethod
    def from_workflow(
        cls, wf: TaskProviderWorkflow, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> BacklogMdProvider | None:
        """The board at `tasks_path`, else at `tasks.options.board` (relative to the workflow file),
        else in `repo`. A missing explicit board raises FileNotFoundError; no board in `repo` gives None."""
        options = BacklogMdOptions.model_validate(wf.tasks.options)
        board = options.board
        explicit = tasks_path or (workflow_path.parent / board if board is not None else None)
        try:
            return cls(
                explicit or repo,
                rules=wf.rules(),
                status_map={str(k): v for k, v in options.status_map.items()} or None,
                blocked_label=wf.tasks.blocked_label,
                check_criteria=options.check_criteria,
                commit=options.commit,
            )
        except FileNotFoundError:
            if explicit is not None:
                raise
            return None

    def __init__(
        self,
        root: Path,
        *,
        rules: StatusRule,
        command: BacklogCommand | None = None,
        status_map: Mapping[str, StatusEntry] | None = None,
        blocked_label: str | None = None,
        comment_author: str = "dopflow",
        check_criteria: bool = True,
        commit: bool | Literal["wave"] = False,
    ) -> None:
        self.root = root.resolve()
        self.board_dir = find_backlog_dir(self.root)
        config = _board_config(self.root, self.board_dir)
        self.task_prefix = str(config.get("task_prefix") or "task")
        types = config.get("types")
        self._has_task_type = isinstance(types, list) and any(str(t).casefold() == "task" for t in types)
        self.command: BacklogCommand = command or default_backlog_command
        self.user_status_map: dict[str, StatusEntry] = dict(status_map or {})
        self.status_map = write_status_map(status_map)
        self.blocked_label = blocked_label
        self.rules: StatusRule = rules
        self.comment_author = comment_author
        self._author_option = _AUTHOR_OPTIONS[0]
        """The one of `_AUTHOR_OPTIONS` the CLI did not refuse last."""
        self.capabilities: set[str] = {"can_create", "can_sync", "can_comment", "can_claim", "can_check_criteria"}
        if not check_criteria:
            # the setting is off: the provider no longer declares the capability, so the engine never asks
            self.capabilities.discard("can_check_criteria")
        self.commit = commit
        self._written: dict[str, str | None] = {}
        """Task key -> the task's file at its first write since the last commit."""
        self.problems: list[tuple[Path, str]] = []
        self._unread: int | None = 0
        self._tasks: dict[str, Task] = {}
        self.sync()

    # -------------------------------------------------------------- reads

    def _id_key(self, task_id: str) -> str:
        """An ID without the board's prefix and leading zeros: with the prefix `task`, `TASK-0007`,
        `task-7` and `7` match."""
        number = re.sub(rf"^{re.escape(self.task_prefix)}-", "", task_id.strip(), flags=re.IGNORECASE)
        return re.sub(r"^0+(?=\d)", "", number)

    def _task_files_in(self, directory: Path) -> list[Path]:
        if not directory.is_dir():
            return []
        name = re.compile(rf"{re.escape(self.task_prefix)}-\d", re.IGNORECASE)
        return sorted(p for p in directory.glob("*.md") if name.match(p.name))

    def _read_task(self, path: Path) -> Task:
        """The task in `path`, with the path in `meta["file"]`."""
        task = parse_task_file(path.read_text(encoding="utf-8"), status_map=self.user_status_map, rules=self.rules)
        task.meta["file"] = str(path)
        return task

    def _task_files(self) -> list[Path]:
        return self._task_files_in(self.board_dir / "tasks")

    def _file_key(self, path: Path) -> str:
        """The key of the ID a task file's name starts with."""
        return self._id_key(path.stem.split(" ")[0])

    def _find_in(self, directory: Path, key: str) -> Task | None:
        """The task in `directory` whose file name carries `key`. Only that file is read: `completed/`
        and `archive/tasks/` hold every task the board is done with.

        Raises:
            BacklogError: the file does not read as a task.
        """
        for path in self._task_files_in(directory):
            if self._file_key(path) != key:
                continue
            try:
                return self._read_task(path)
            except _UNREADABLE as exc:
                raise BacklogError(f"cannot read {path}: {exc}") from exc
        return None

    def sync(self) -> None:
        """Re-read every active task file (drops in-memory overlays). A file that
        does not parse, such as one another process is writing, keeps the task as last read, and a
        `tasks/` folder that cannot be entered keeps all of them."""
        folder = self.board_dir / "tasks"
        try:
            _list_folder(folder)
        except OSError as exc:
            log.warning("cannot read %s: %s", folder, exc)
            self._unread = None
            return
        known = {str(t.meta.get("file")): (key, t) for key, t in self._tasks.items()}
        tasks: dict[str, Task] = {}
        problems: list[tuple[Path, str]] = []
        for path in self._task_files():
            try:
                task = self._read_task(path)
            except (ValueError, TypeError, yaml.YAMLError) as exc:
                problems.append((path, str(exc)))
                if str(path) in known:
                    key, task = known[str(path)]
                    tasks[key] = task
                continue
            tasks[self._id_key(task.id)] = task
        # assigned once the whole board is read: `count_unread_tasks` may be called meanwhile
        kept = {str(task.meta.get("file")) for task in tasks.values()}
        self.problems = problems
        self._tasks = tasks
        self._unread = sum(str(path) not in kept for path, _ in problems)

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        q = query or {}
        out = list(self._tasks.values())
        if status := q.get("status"):
            out = [t for t in out if t.status == status]
        if label := q.get("label"):
            out = [t for t in out if label in t.labels]
        if kind := q.get("kind"):
            out = [t for t in out if t.kind == kind]
        if milestone := q.get("milestone"):
            out = [t for t in out if t.meta.get("milestone") == milestone]
        return out

    def count_unread_tasks(self) -> int | None:
        """The active task files `list_tasks` holds nothing of: those that did not parse at the last
        `sync`, unless an earlier one had read them. None when that `sync` could not enter `tasks/`,
        so how many are missing is unknown."""
        return self._unread

    def list_done_tasks(self) -> DoneTasks:
        """The tasks in `completed/` and the done ones in `archive/tasks/`, read from the files at
        each call and kept nowhere. A file that does not read as a task is counted as unread, and a
        folder that cannot be entered leaves `searched` False."""
        done: list[Task] = []
        unread = 0
        searched = True
        for directory, archived in ((("completed",), False), (("archive", "tasks"), True)):
            folder = self.board_dir.joinpath(*directory)
            try:
                _list_folder(folder)
            except OSError as exc:
                log.warning("cannot read %s: %s", folder, exc)
                searched = False
                continue
            for path in self._task_files_in(folder):
                try:
                    task = self._read_task(path)
                except _UNREADABLE as exc:
                    log.warning("cannot read %s: %s", path, exc)
                    unread += 1
                    continue
                if not archived or task.status == "done":
                    done.append(task)
        return DoneTasks(tasks=done, unread=unread, searched=searched)

    def get_task(self, task_id: str) -> Task:
        key = self._id_key(task_id)
        task = self._tasks.get(key)
        if task is not None:
            return task
        for path, problem in self.problems:
            if self._file_key(path) == key:
                raise BacklogError(f"cannot read {path}: {problem}")
        completed = self._find_in(self.board_dir / "completed", key)
        if completed is not None:
            return completed
        archived = self._find_in(self.board_dir / "archive" / "tasks", key)
        if archived is not None:
            archived.meta["archived"] = True
            return archived
        raise KeyError(f"Task not found: {task_id}")

    # -------------------------------------------------------------- writes (backlog CLI)

    def _mark_written(self, task: Task) -> None:
        self._written.setdefault(self._id_key(task.id), task.meta.get("file"))

    def _check_unchanged(self, task: Task, refusal: BacklogError) -> None:
        """Raise `AssignmentChangedError` when the board holds other assignees or another status for
        `task` than dopflow last read: someone else took the task on in the meantime."""
        try:
            board = self._read_task(Path(str(task.meta["file"])))
        except _UNREADABLE as exc:
            raise BacklogError(f"cannot read {task.id} again before taking it over: {exc}") from refusal
        if _holders(board) != _holders(task) or board.status != task.status:
            holders = ", ".join(board.meta["assignees"]) or "nobody"
            raise AssignmentChangedError(
                f"{task.id} changed on the board since dopflow read it: "
                f"it is {board.meta['status_raw']!r} and assigned to {holders}"
            ) from refusal

    def _edit(self, task_id: str, *args: str, force_unmet: bool = False) -> str:
        """Run `backlog task edit` and repeat it with the confirmation the CLI asks for.

        Backlog.md 2.0 refuses `-a` on a task that has an assignee and names a revision; the call
        repeats with it while the task is as dopflow last read it. With `force_unmet`, a final status
        refused for unchecked items repeats with `--force`, which leaves them unchecked."""
        task = self.get_task(task_id)
        call = ["task", "edit", task_id, *args]
        while True:
            try:
                out = self.command(call, self.root)
                break
            except BacklogError as exc:
                guard = _TAKE_OVER.search(str(exc))
                if guard is not None and "-a" in args and "--take-over" not in call:
                    self._check_unchanged(task, exc)
                    call += ["--take-over", guard.group(1)]
                elif force_unmet and _UNMET_REFUSAL in str(exc) and "--force" not in call:
                    call.append("--force")
                else:
                    raise
        self._mark_written(task)
        return out

    def claim(self, task_id: str, owner: str) -> bool:
        task = self.get_task(task_id)
        if task.status != "ready":
            return False
        assignee = owner if owner.startswith("@") else f"@{owner}"
        args = ["-s", self.status_map["in_progress"], "-a", assignee]
        if note := _takeover_note(None, task.meta.get("assignees") or [], assignee):
            args += ["--append-notes", note]
        try:
            self._edit(task.id, *args)
        except AssignmentChangedError:
            return False
        task.status = "in_progress"
        task.meta["status_raw"] = self.status_map["in_progress"]
        task.meta["assignees"] = [assignee]
        return True

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        """Write `status`; `blocked` without a mapped status adds `blocked_label`, and any other
        status removes that label again, so the task reads back as written. `owner` becomes the
        assignee."""
        task = self.get_task(task_id)
        args: list[str] = []
        board_status = self.status_map.get(status)
        if status == "blocked" and board_status is None:
            if not self.blocked_label:
                raise BacklogError(
                    f"cannot set {task.id} blocked: configure tasks.options.status_map.blocked or tasks.blocked_label"
                )
            args += ["--add-label", self.blocked_label]
        elif board_status is None:
            raise BacklogError(f"cannot set {task.id} {status}: tasks.options.status_map has no '{status}'")
        else:
            args += ["-s", board_status]
            if self.blocked_label and self.blocked_label in task.labels:
                args += ["--remove-label", self.blocked_label]
        assignee = None
        if owner:
            assignee = owner if owner.startswith("@") else f"@{owner}"
            args += ["-a", assignee]
            note = _takeover_note(note, task.meta.get("assignees") or [], assignee)
        if note:
            args += ["--append-notes", note]
        # the workflow decides that the task is done, whether or not every item is checked
        self._edit(task.id, *args, force_unmet=status == "done")
        task.status = status
        if assignee:
            task.meta["assignees"] = [assignee]
        if board_status is not None:
            task.meta["status_raw"] = board_status
            if self.blocked_label in task.labels:
                task.labels.remove(self.blocked_label)
        elif self.blocked_label is not None and self.blocked_label not in task.labels:
            task.labels.append(self.blocked_label)

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        task = self.get_task(task_id)
        args: list[str] = []
        for lab in add:
            args += ["--add-label", lab]
        for lab in remove:
            args += ["--remove-label", lab]
        if not args:
            return
        self._edit(task.id, *args)
        task.labels = [lab for lab in task.labels if lab not in remove]
        task.labels += [lab for lab in add if lab not in task.labels]

    def add_comment(self, task_id: str, body: str) -> None:
        task = self.get_task(task_id)
        # Backlog reserves standalone `---` lines inside comments.
        safe = "\n".join("- - -" if ln.strip() == "---" else ln for ln in body.splitlines())
        try:
            self._edit(task.id, "--comment", safe, self._author_option, self.comment_author)
        except BacklogError as exc:
            if f"unknown option '{self._author_option}'" not in str(exc):
                raise
            other = _AUTHOR_OPTIONS[1 - _AUTHOR_OPTIONS.index(self._author_option)]
            self._edit(task.id, "--comment", safe, other, self.comment_author)
            self._author_option = other
        task.meta.setdefault("comments", []).append(safe)

    def append_note(self, task_id: str, body: str) -> None:
        """Append `body` to the task's notes section without altering its status or labels."""
        task = self.get_task(task_id)
        self._edit(task.id, "--append-notes", body)
        existing = str(task.meta.get("notes") or "")
        task.meta["notes"] = f"{existing}\n\n{body}" if existing else body

    def record_run(self, task_id: str, run_id: str) -> None:
        """Record `run_id` in the task file's front matter `runs` list (deduplicated, preserving order)."""
        task = self.get_task(task_id)
        if run_id in task.runs:
            return
        task.runs.append(run_id)
        file_path = task.meta.get("file")
        if not file_path:
            return
        path = Path(str(file_path))
        if not path.is_file():
            return
        text = path.read_text(encoding="utf-8")
        lines = text.replace("\r\n", "\n").split("\n")
        if not lines or lines[0] != "---":
            return
        try:
            close = lines.index("---", 1)
        except ValueError:
            return
        front_lines = lines[1:close]
        front = yaml.safe_load("\n".join(front_lines)) or {}
        if not isinstance(front, dict):
            return
        runs = _as_list(front.get("runs"))
        if run_id not in runs:
            runs.append(run_id)
        runs_block = ["runs:", *(f"  - {r}" for r in runs)]
        start_idx = next((i for i, ln in enumerate(front_lines) if re.match(r"^runs\s*:", ln)), None)
        if start_idx is None:
            new_front_lines = [*front_lines, *runs_block]
        else:
            end_idx = start_idx + 1
            while end_idx < len(front_lines) and (not front_lines[end_idx] or front_lines[end_idx][0].isspace()):
                end_idx += 1
            new_front_lines = [*front_lines[:start_idx], *runs_block, *front_lines[end_idx:]]
        rest = "\n".join(lines[close + 1 :])
        updated = "---\n" + "\n".join(new_front_lines) + "\n---\n" + rest
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(path)
        self._mark_written(task)

    def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
        task = self.get_task(task_id)
        args: list[str] = []
        for n in sorted(set(ac)):
            args += ["--check-ac", str(n)]
        for n in sorted(set(dod)):
            args += ["--check-dod", str(n)]
        if not args:
            return
        self._edit(task.id, *args)
        for items, numbers in ((task.criteria, set(ac)), (task.dod, set(dod))):
            for item in items:
                if item.number in numbers:
                    item.checked = True

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        """`backlog task create` with the spec's status mapped through `status_map`; a tier becomes
        the label `tier:<tier>`. Every label reaches the board. The kind `task` is passed as the type
        only where the board's `types` list it, since the CLI refuses a type the board does not list."""
        board_status = self.status_map.get(spec.status)
        if board_status is None:
            raise BacklogError(f"cannot create a task in {spec.status}: tasks.options.status_map has no '{spec.status}'")
        args = ["task", "create", spec.title, "-s", board_status]
        if spec.description:
            args += ["-d", spec.description]
        if spec.kind and (spec.kind != "task" or self._has_task_type):
            args += ["--type", spec.kind]
        labels = list(dict.fromkeys(spec.labels))
        if spec.tier:
            labels.append(f"tier:{spec.tier}")
        if labels:
            args += ["-l", ",".join(labels)]
        for crit in spec.criteria:
            args += ["--ac", crit]
        if spec.parent_id:
            args += ["-p", spec.parent_id]
        if spec.dependencies:
            args += ["--depends-on", ",".join(str(dep) for dep in spec.dependencies)]
        out = self.command(args, self.root)
        m = re.search(rf"\b({re.escape(self.task_prefix)}-\d+(?:\.\d+)*)\b", out, re.IGNORECASE)
        if not m:
            raise BacklogError(f"backlog task create printed no task ID: {out.strip()[:200]}")
        self.sync()
        created = self.get_task(m.group(1))
        self._mark_written(created)
        return CreatedTask(task=created)

    # -------------------------------------------------------------- version control

    def commit_writes(self, reason: str, *, scope: CommitScope = "run") -> None:
        """Commit the files of the tasks written since the last commit, with the option `commit`.

        With `commit: wave`, unit runs of a wave (`scope="unit"`) leave their writes uncommitted
        for the wave run to commit once when it ends. Only written task files enter the commit,
        whatever else is changed or staged in the board's repo; a task whose file moved since, such as
        into `completed/`, enters it with both paths. With `commit: true`, tasks of units
        that still run enter it as they stand. A failed commit raises `BacklogError` and keeps the
        tasks for the next one."""
        if not self.commit or not self._written:
            return
        if self.commit == "wave" and scope == "unit":
            return
        tasks = [self.get_task(key) for key in sorted(self._written)]
        if not all(Path(str(t.meta["file"])).is_file() for t in tasks):
            self.sync()
            tasks = [self.get_task(key) for key in sorted(self._written)]
        files = [str(t.meta["file"]) for t in tasks]
        moved = [f for f in self._written.values() if f and f not in files]
        # git refuses a path it neither tracks nor finds, such as a new task's file that moved on
        files += [f for f in moved if self._git("ls-files", "--", f)]
        if self._git("status", "--porcelain", "--", *files):
            named = ", ".join(f"{t.id} {t.status}" for t in tasks[:_NAMED_TASKS])
            rest = f" and {len(tasks) - _NAMED_TASKS} more" if len(tasks) > _NAMED_TASKS else ""
            self._git("add", "--", *files)
            self._git("commit", "-q", "-m", f"Update board: {named}{rest}", "-m", reason, "--only", "--", *files)
        self._written.clear()

    def _git(self, *args: str) -> str:
        """Run git in the board's repo, waiting a moment for another git command to end."""
        for attempt in range(_LOCK_ATTEMPTS):
            proc = subprocess.run(
                ["git", "--literal-pathspecs", *args],
                cwd=str(self.board_dir),
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
                start_new_session=True,  # a Ctrl-C in the terminal must not break off a running command
            )
            if proc.returncode == 0:
                return proc.stdout
            if "index.lock" not in proc.stderr:
                break
            if attempt < _LOCK_ATTEMPTS - 1:
                time.sleep(_LOCK_WAIT_S)
        raise BacklogError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
