"""The machine's project list (`~/.config/dop/projects.toml`).

One TOML file per machine names every project with its repositories (and each
repository's workflow), task boards by task prefix, runs folders, lanes folders,
test-run folders, handoff folder, and plugins.

Errors — including a folder that does not exist or a name used twice — are
reported with the file path and 1-based line number where they stand.
"""

from __future__ import annotations

import glob as globlib
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DOP_PROJECTS_ENV = "DOP_PROJECTS"
DEFAULT_PROJECTS_PATH = Path.home() / ".config" / "dop" / "projects.toml"

_TOP_KEYS = ("plugins", "projects")
_PROJECT_KEYS = (
    "root",
    "folder",
    "repos",
    "boards",
    "runs",
    "lanes",
    "checks",
    "automation",
    "handoffs",
    "evaluations",
    "feedback",
    "findings",
    "audit",
    "audit_checks",
    "yard",
    "plugins",
)
_REPO_KEYS = ("path", "workflow")
_BOARD_KEYS = ("board", "repo")
_YARD_KEYS = ("send", "details")

_LINE_IN_TOML_ERR = re.compile(r"\(at line (\d+)")
_STRING_LITERAL = re.compile(r'"((?:\\.|[^"\\])*)"|\'([^\']*)\'')
_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_KEY_RE = re.compile(r"""^\s*("[^"]+"|'[^']+'|[A-Za-z0-9_-]+)\s*=\s*(.*)$""")


class ProjectsError(ValueError):
    """A `projects.toml` file that cannot be used; names the file and line."""

    def __init__(self, path: Path, message: str, line: int | None = None) -> None:
        self.path = path
        self.line = line
        self.detail = message
        where = f"{path}:{line}" if line is not None else str(path)
        super().__init__(f"{where}: {message}")


@dataclass(frozen=True)
class ProjectRepo:
    """One repository belonging to a project."""

    name: str
    path: Path
    workflow: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "workflow": str(self.workflow) if self.workflow is not None else None,
        }


@dataclass(frozen=True)
class ProjectBoard:
    """One task board mapped by its uppercase task prefix."""

    prefix: str
    board: Path
    repo: Path

    def to_dict(self) -> dict[str, str]:
        return {
            "prefix": self.prefix,
            "board": str(self.board),
            "repo": str(self.repo),
        }


@dataclass(frozen=True)
class ProjectYard:
    """Whether `dop yard follow` sends this project's runs to the hosted yard, and with details."""

    send: bool = False
    details: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "send": self.send,
            "details": self.details,
        }


@dataclass(frozen=True)
class ProjectEntry:
    """One project in `~/.config/dop/projects.toml`."""

    name: str
    root: Path | None
    folder: Path
    repos: tuple[ProjectRepo, ...]
    boards: tuple[ProjectBoard, ...]
    runs: tuple[str, ...]
    lanes: tuple[str, ...]
    checks: tuple[str, ...]
    automation: tuple[str, ...]
    handoffs: Path | None
    plugins: tuple[str, ...]
    evaluations: Path | None = None
    feedback: Path | None = None
    findings: Path | None = None
    audit: Path | None = None
    audit_checks: Path | None = None
    yard: ProjectYard = ProjectYard()

    def runs_dirs(self) -> tuple[Path, ...]:
        """Concrete runs directories, expanding any `*` globs against the filesystem now."""
        return _expand_dir_entries(self.runs)

    def lane_dirs(self) -> tuple[Path, ...]:
        """Concrete lanes directories, expanding any `*` globs against the filesystem now."""
        return _expand_dir_entries(self.lanes)

    def check_dirs(self) -> tuple[Path, ...]:
        """Concrete test-run directories, expanding any `*` globs against the filesystem now."""
        return _expand_dir_entries(self.checks)

    def primary_runs_dir(self) -> Path:
        """Primary writable runs directory: first non-glob entry in `runs`, else `<anchor>/.dopflow/runs`."""
        for entry in self.runs:
            if not _has_glob(entry):
                return Path(entry)
        return (self.root or self.folder) / ".dopflow" / "runs"

    def primary_lanes_dir(self) -> Path:
        """Primary writable lanes directory: first non-glob entry in `lanes`, else `<anchor>/.dopflow/worktrees`."""
        for entry in self.lanes:
            if not _has_glob(entry):
                return Path(entry)
        return (self.root or self.folder) / ".dopflow" / "worktrees"

    def feedback_path(self) -> Path | None:
        """Configured feedback file, or `<evaluations>/feedback.jsonl` when `evaluations` is set."""
        if self.feedback is not None:
            return self.feedback
        if self.evaluations is not None:
            return self.evaluations / "feedback.jsonl"
        return None

    def repo_for_path(self, target: Path, *, main: Path | None = None) -> ProjectRepo | None:
        """The repository of this project holding `target` or its main checkout `main`, deepest first."""
        resolved_target = target.resolve()
        resolved_main = main.resolve() if main is not None else None
        best: tuple[int, ProjectRepo] | None = None
        for repo in self.repos:
            repo_root = repo.path.resolve()
            if resolved_target.is_relative_to(repo_root) or (
                resolved_main is not None and resolved_main.is_relative_to(repo_root)
            ):
                depth = len(repo_root.parts)
                if best is None or depth > best[0]:
                    best = (depth, repo)
        return best[1] if best is not None else None

    def default_repo(self) -> ProjectRepo | None:
        """The repository matching `folder`, or the sole repository of the project, else None."""
        folder_root = self.folder.resolve()
        for repo in self.repos:
            if repo.path.resolve() == folder_root:
                return repo
        return self.repos[0] if len(self.repos) == 1 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "root": str(self.root) if self.root is not None else None,
            "folder": str(self.folder),
            "repos": {repo.name: repo.to_dict() for repo in self.repos},
            "boards": {board.prefix: board.to_dict() for board in self.boards},
            "runs": [str(p) for p in self.runs_dirs()],
            "runs_patterns": list(self.runs),
            "lanes": [str(p) for p in self.lane_dirs()],
            "lanes_patterns": list(self.lanes),
            "checks": [str(p) for p in self.check_dirs()],
            "checks_patterns": list(self.checks),
            "automation": list(self.automation),
            "handoffs": str(self.handoffs) if self.handoffs is not None else None,
            "evaluations": str(self.evaluations) if self.evaluations is not None else None,
            "feedback": str(self.feedback_path()) if self.feedback_path() is not None else None,
            "findings": str(self.findings) if self.findings is not None else None,
            "audit": str(self.audit) if self.audit is not None else None,
            "audit_checks": str(self.audit_checks) if self.audit_checks is not None else None,
            "yard": self.yard.to_dict(),
            "plugins": list(self.plugins),
        }


@dataclass(frozen=True)
class ResolvedProject:
    """A project matched from `projects.toml`, together with the repository matched inside it."""

    project: ProjectEntry
    repo: ProjectRepo | None = None

    @property
    def name(self) -> str:
        return self.project.name


@dataclass(frozen=True)
class ProjectsCatalog:
    """The parsed and validated contents of `projects.toml`."""

    path: Path
    plugins: tuple[str, ...]
    projects: tuple[ProjectEntry, ...]

    def names(self) -> tuple[str, ...]:
        """Project names in declaration order."""
        return tuple(p.name for p in self.projects)

    def by_name(self, name: str) -> ProjectEntry | None:
        """The project with `name`, or None."""
        for project in self.projects:
            if project.name == name:
                return project
        return None

    def yard_send_projects(self) -> tuple[ProjectEntry, ...]:
        """Projects whose entry allows `dop yard follow` to send runs."""
        return tuple(project for project in self.projects if project.yard.send)

    def resolve(
        self,
        cwd: Path | None = None,
        *,
        project_name: str | None = None,
        main_checkout_fn: Callable[[Path], Path] | None = None,
    ) -> ResolvedProject | None:
        """Resolve a project from `--project NAME` (which wins) or from `cwd` (including subfolders and linked worktrees)."""
        target = (cwd if cwd is not None else Path.cwd()).resolve()
        main = main_checkout_fn(target).resolve() if main_checkout_fn is not None else target

        if project_name is not None:
            project = self.by_name(project_name)
            if project is None:
                known = ", ".join(self.names())
                raise ProjectsError(self.path, f"unknown project '{project_name}' (known projects: {known})")
            repo = project.repo_for_path(target, main=main) or project.default_repo()
            return ResolvedProject(project=project, repo=repo)

        best_repo: tuple[int, ProjectEntry, ProjectRepo] | None = None
        for project in self.projects:
            if (repo := project.repo_for_path(target, main=main)) is not None:
                depth = len(repo.path.resolve().parts)
                if best_repo is None or depth > best_repo[0]:
                    best_repo = (depth, project, repo)
        if best_repo is not None:
            return ResolvedProject(project=best_repo[1], repo=best_repo[2])

        best_anchor: tuple[int, ProjectEntry] | None = None
        for project in self.projects:
            for anchor in (project.folder, project.root):
                if anchor is None:
                    continue
                anchor_root = anchor.resolve()
                if target.is_relative_to(anchor_root) or main.is_relative_to(anchor_root):
                    depth = len(anchor_root.parts)
                    if best_anchor is None or depth > best_anchor[0]:
                        best_anchor = (depth, project)
        if best_anchor is not None:
            return ResolvedProject(project=best_anchor[1], repo=None)
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "plugins": list(self.plugins),
            "projects": [project.to_dict() for project in self.projects],
        }


def projects_path(path: Path | None = None) -> Path:
    """The projects file in effect: explicit `path`, else `$DOP_PROJECTS`, else `~/.config/dop/projects.toml`."""
    if path is not None:
        return path.expanduser()
    if env := os.environ.get(DOP_PROJECTS_ENV):
        return Path(env).expanduser()
    return DEFAULT_PROJECTS_PATH


def load_projects(path: Path | None = None, *, check_exists: bool = True) -> ProjectsCatalog:
    """Read and validate `projects.toml`.

    Args:
        path: Explicit file path; defaults to `$DOP_PROJECTS` or `~/.config/dop/projects.toml`.
        check_exists: When True (the default), verify that every named folder and workflow file exists.

    Returns:
        The validated `ProjectsCatalog`.

    Raises:
        ProjectsError: The file is missing, invalid TOML, uses unknown keys, repeats a name,
            or points to a folder or workflow file that does not exist (with the line number).
    """
    target = projects_path(path)
    try:
        raw_text = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ProjectsError(target, "projects file does not exist") from exc
    except OSError as exc:
        raise ProjectsError(target, f"cannot read file: {exc}") from exc

    return parse_projects(raw_text, path=target, check_exists=check_exists)


def resolve_project(
    cwd: Path | None = None,
    *,
    project_name: str | None = None,
    path: Path | None = None,
    main_checkout_fn: Callable[[Path], Path] | None = None,
) -> ResolvedProject | None:
    """Resolve the active project from `projects.toml`, or None when outside every listed project.

    When `project_name` is given (`--project NAME`), it wins over `cwd` and raises `ProjectsError`
    if `projects.toml` does not exist or does not list that project. When `project_name` is None and
    `projects.toml` does not exist, returns None.
    """
    target = projects_path(path)
    if not target.is_file():
        if project_name is not None:
            raise ProjectsError(target, f"cannot select project '{project_name}': projects file does not exist")
        return None
    catalog = load_projects(target, check_exists=False)
    if main_checkout_fn is None:
        from dopflow.paths import main_checkout

        main_checkout_fn = main_checkout
    return catalog.resolve(cwd, project_name=project_name, main_checkout_fn=main_checkout_fn)


def parse_projects(raw_text: str, *, path: Path, check_exists: bool = True) -> ProjectsCatalog:
    """Parse and validate raw TOML text for `projects.toml`."""
    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        line_match = _LINE_IN_TOML_ERR.search(str(exc))
        line = int(line_match.group(1)) if line_match else None
        raise ProjectsError(path, f"invalid TOML: {exc}", line=line) from exc

    index = _TomlLineIndex(raw_text)
    _check_keys(data, _TOP_KEYS, (), index, path)

    global_plugins = _parse_string_list(data.get("plugins", []), ("plugins",), index, path, unique=True)

    raw_projects = data.get("projects")
    if not isinstance(raw_projects, dict) or not raw_projects:
        raise ProjectsError(
            path,
            "expected at least one [projects.<name>] entry",
            line=index.line_of(("projects",)) or 1,
        )

    seen_projects: dict[str, int | None] = {}
    seen_prefixes: dict[str, tuple[str, int | None]] = {}
    entries: list[ProjectEntry] = []

    for name, raw_entry in raw_projects.items():
        section = ("projects", name)
        entry_line = index.line_of(section)
        if not name.strip():
            raise ProjectsError(path, "project name must not be empty", line=entry_line)
        lowered = name.lower()
        if lowered in seen_projects:
            first = seen_projects[lowered]
            hint = f" (first at line {first})" if first is not None else ""
            raise ProjectsError(path, f"project name '{name}' is used twice{hint}", line=entry_line)
        seen_projects[lowered] = entry_line

        if not isinstance(raw_entry, dict):
            raise ProjectsError(path, f"[projects.{name}]: expected a table", line=entry_line)
        _check_keys(raw_entry, _PROJECT_KEYS, section, index, path)

        root_path: Path | None = None
        if "root" in raw_entry:
            root_raw = _expect_str(raw_entry["root"], (*section, "root"), index, path)
            root_path = _check_dir(root_raw, (*section, "root"), index, path, check_exists=check_exists)

        repos = _parse_repos(raw_entry.get("repos"), section, index, path, check_exists=check_exists)
        repo_by_name = {repo.name: repo.path for repo in repos}

        if "folder" in raw_entry:
            folder_raw = _expect_str(raw_entry["folder"], (*section, "folder"), index, path)
            folder_path = _check_dir(folder_raw, (*section, "folder"), index, path, check_exists=check_exists)
        else:
            folder_path = repos[0].path if repos else (root_path or Path.home())

        boards = _parse_boards(
            raw_entry.get("boards", {}),
            section,
            repo_by_name,
            folder_path,
            seen_prefixes,
            index,
            path,
            check_exists=check_exists,
        )

        runs = _parse_dir_patterns(raw_entry.get("runs", []), (*section, "runs"), index, path, check_exists=check_exists)
        lanes = _parse_dir_patterns(raw_entry.get("lanes", []), (*section, "lanes"), index, path, check_exists=check_exists)
        checks = _parse_dir_patterns(raw_entry.get("checks", []), (*section, "checks"), index, path, check_exists=check_exists)
        automation = tuple(
            str(Path(item).expanduser())
            for item in _parse_string_list(raw_entry.get("automation", []), (*section, "automation"), index, path, unique=True)
        )

        handoffs_path: Path | None = None
        if "handoffs" in raw_entry:
            handoffs_raw = _expect_str(raw_entry["handoffs"], (*section, "handoffs"), index, path)
            handoffs_path = _check_dir(handoffs_raw, (*section, "handoffs"), index, path, check_exists=check_exists)

        evaluations_path: Path | None = None
        if "evaluations" in raw_entry:
            eval_raw = _expect_str(raw_entry["evaluations"], (*section, "evaluations"), index, path)
            evaluations_path = _check_dir(eval_raw, (*section, "evaluations"), index, path, check_exists=check_exists)

        feedback_path: Path | None = None
        if "feedback" in raw_entry:
            fb_raw = _expect_str(raw_entry["feedback"], (*section, "feedback"), index, path)
            feedback_path = _check_file_path(fb_raw, (*section, "feedback"), index, path, check_exists=check_exists)

        findings_path: Path | None = None
        if "findings" in raw_entry:
            fn_raw = _expect_str(raw_entry["findings"], (*section, "findings"), index, path)
            findings_path = _check_file_path(fn_raw, (*section, "findings"), index, path, check_exists=check_exists)

        audit_path: Path | None = None
        if "audit" in raw_entry:
            au_raw = _expect_str(raw_entry["audit"], (*section, "audit"), index, path)
            audit_path = _check_dir(au_raw, (*section, "audit"), index, path, check_exists=check_exists)

        audit_checks_path: Path | None = None
        if "audit_checks" in raw_entry:
            ac_raw = _expect_str(raw_entry["audit_checks"], (*section, "audit_checks"), index, path)
            audit_checks_path = _check_dir(ac_raw, (*section, "audit_checks"), index, path, check_exists=check_exists)

        yard_cfg = _parse_yard(raw_entry.get("yard"), (*section, "yard"), index, path)

        plugins = _parse_string_list(raw_entry.get("plugins", []), (*section, "plugins"), index, path, unique=True)

        entries.append(
            ProjectEntry(
                name=name,
                root=root_path,
                folder=folder_path,
                repos=repos,
                boards=boards,
                runs=runs,
                lanes=lanes,
                checks=checks,
                automation=automation,
                handoffs=handoffs_path,
                plugins=plugins,
                evaluations=evaluations_path,
                feedback=feedback_path,
                findings=findings_path,
                audit=audit_path,
                audit_checks=audit_checks_path,
                yard=yard_cfg,
            )
        )

    return ProjectsCatalog(path=path, plugins=global_plugins, projects=tuple(entries))


def _parse_repos(
    raw: Any,
    section: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
    *,
    check_exists: bool,
) -> tuple[ProjectRepo, ...]:
    repos_path = (*section, "repos")
    if not isinstance(raw, dict) or not raw:
        raise ProjectsError(
            path,
            f"{_dot(section)}: expected at least one repository under `repos`",
            line=index.line_of(repos_path) or index.line_of(section),
        )
    result: list[ProjectRepo] = []
    seen: dict[str, int | None] = {}
    for repo_name, value in raw.items():
        repo_key = (*repos_path, repo_name)
        repo_line = index.line_of(repo_key)
        lowered = repo_name.lower()
        if lowered in seen:
            first = seen[lowered]
            hint = f" (first at line {first})" if first is not None else ""
            raise ProjectsError(path, f"repo name '{repo_name}' is used twice{hint}", line=repo_line)
        seen[lowered] = repo_line

        if isinstance(value, str):
            repo_dir = _check_dir(value, repo_key, index, path, check_exists=check_exists)
            result.append(ProjectRepo(name=repo_name, path=repo_dir, workflow=None))
        elif isinstance(value, dict):
            _check_keys(value, _REPO_KEYS, repo_key, index, path)
            if "path" not in value:
                raise ProjectsError(path, f"{_dot(repo_key)}: missing `path`", line=repo_line)
            dir_raw = _expect_str(value["path"], (*repo_key, "path"), index, path)
            repo_dir = _check_dir(dir_raw, (*repo_key, "path"), index, path, check_exists=check_exists)
            workflow_path: Path | None = None
            if "workflow" in value:
                wf_raw = _expect_str(value["workflow"], (*repo_key, "workflow"), index, path)
                wf_candidate = Path(wf_raw).expanduser()
                if not wf_candidate.is_absolute():
                    wf_candidate = (repo_dir / wf_candidate).resolve()
                if check_exists and not wf_candidate.is_file():
                    wf_line = index.value_line((*repo_key, "workflow"), wf_raw) or index.line_of((*repo_key, "workflow"))
                    raise ProjectsError(
                        path,
                        f"workflow file does not exist: {wf_candidate}",
                        line=wf_line,
                    )
                workflow_path = wf_candidate
            result.append(ProjectRepo(name=repo_name, path=repo_dir, workflow=workflow_path))
        else:
            raise ProjectsError(path, f"{_dot(repo_key)}: expected a path string or table", line=repo_line)
    return tuple(result)


def _parse_boards(
    raw: Any,
    section: tuple[str, ...],
    repo_by_name: dict[str, Path],
    default_repo: Path,
    seen_prefixes: dict[str, tuple[str, int | None]],
    index: _TomlLineIndex,
    path: Path,
    *,
    check_exists: bool,
) -> tuple[ProjectBoard, ...]:
    boards_path = (*section, "boards")
    if not isinstance(raw, dict):
        raise ProjectsError(path, f"{_dot(boards_path)}: expected a table", line=index.line_of(boards_path))
    result: list[ProjectBoard] = []
    for prefix, value in raw.items():
        board_key = (*boards_path, prefix)
        board_line = index.line_of(board_key)
        upper = prefix.upper()
        if not upper.strip():
            raise ProjectsError(path, "task prefix must not be empty", line=board_line)
        if upper in seen_prefixes:
            prev_project, first = seen_prefixes[upper]
            hint = f" (first in '{prev_project}' at line {first})" if first is not None else f" (first in '{prev_project}')"
            raise ProjectsError(path, f"task prefix '{prefix}' is used twice{hint}", line=board_line)
        seen_prefixes[upper] = (section[-1], board_line)

        if isinstance(value, str):
            board_dir = _check_dir(value, board_key, index, path, check_exists=check_exists)
            result.append(ProjectBoard(prefix=upper, board=board_dir, repo=default_repo))
        elif isinstance(value, dict):
            _check_keys(value, _BOARD_KEYS, board_key, index, path)
            if "board" not in value:
                raise ProjectsError(path, f"{_dot(board_key)}: missing `board`", line=board_line)
            board_raw = _expect_str(value["board"], (*board_key, "board"), index, path)
            board_dir = _check_dir(board_raw, (*board_key, "board"), index, path, check_exists=check_exists)
            if "repo" in value:
                repo_ref = _expect_str(value["repo"], (*board_key, "repo"), index, path)
                if repo_ref in repo_by_name:
                    repo_dir = repo_by_name[repo_ref]
                elif "/" in repo_ref or repo_ref.startswith("~"):
                    repo_dir = _check_dir(repo_ref, (*board_key, "repo"), index, path, check_exists=check_exists)
                else:
                    known = ", ".join(sorted(repo_by_name))
                    ref_line = index.value_line((*board_key, "repo"), repo_ref) or index.line_of((*board_key, "repo"))
                    raise ProjectsError(
                        path,
                        f"{_dot((*board_key, 'repo'))}: unknown repo '{repo_ref}' (repos in this project: {known})",
                        line=ref_line,
                    )
            else:
                repo_dir = default_repo
            result.append(ProjectBoard(prefix=upper, board=board_dir, repo=repo_dir))
        else:
            raise ProjectsError(path, f"{_dot(board_key)}: expected a path string or table", line=board_line)
    return tuple(result)


def _parse_dir_patterns(
    raw: Any,
    key_path: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
    *,
    check_exists: bool,
) -> tuple[str, ...]:
    items = _parse_string_list(raw, key_path, index, path, unique=True)
    expanded: list[str] = []
    for item in items:
        item_line = index.value_line(key_path, item) or index.line_of(key_path)
        full = str(Path(item).expanduser())
        if not Path(full).is_absolute():
            raise ProjectsError(path, f"{_dot(key_path)}: path must be absolute or start with `~`: {item}", line=item_line)
        if check_exists:
            if "*" in full:
                base = _glob_static_base(full)
                if not base.is_dir():
                    raise ProjectsError(path, f"folder does not exist: {base}", line=item_line)
            elif not Path(full).is_dir():
                raise ProjectsError(path, f"folder does not exist: {full}", line=item_line)
        expanded.append(full)
    return tuple(expanded)


def _glob_static_base(pattern: str) -> Path:
    """The deepest concrete directory prefix before the first `*` wildcard segment."""
    parts = Path(pattern).parts
    concrete: list[str] = []
    for part in parts:
        if "*" in part or "?" in part or "[" in part:
            break
        concrete.append(part)
    return Path(*concrete) if concrete else Path("/")


def _expand_dir_entries(entries: tuple[str, ...]) -> tuple[Path, ...]:
    result: list[Path] = []
    seen: set[Path] = set()
    for entry in entries:
        candidates = [Path(match) for match in sorted(globlib.glob(entry))] if "*" in entry else [Path(entry)]
        for candidate in candidates:
            if candidate.is_dir() and candidate not in seen:
                seen.add(candidate)
                result.append(candidate)
    return tuple(result)


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in ("*", "?", "["))


def _parse_yard(
    raw: Any,
    key_path: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
) -> ProjectYard:
    if raw is None:
        return ProjectYard()
    if isinstance(raw, bool):
        return ProjectYard(send=raw, details=False)
    if isinstance(raw, dict):
        _check_keys(raw, _YARD_KEYS, key_path, index, path)
        send = raw.get("send", False)
        details = raw.get("details", False)
        if not isinstance(send, bool):
            raise ProjectsError(path, f"{_dot((*key_path, 'send'))}: expected true or false", line=index.line_of((*key_path, "send")))
        if not isinstance(details, bool):
            raise ProjectsError(path, f"{_dot((*key_path, 'details'))}: expected true or false", line=index.line_of((*key_path, "details")))
        return ProjectYard(send=send, details=details)
    raise ProjectsError(path, f"{_dot(key_path)}: expected true, false, or a table with `send` / `details`", line=index.line_of(key_path))


def _check_file_path(
    raw: str,
    key_path: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
    *,
    check_exists: bool,
) -> Path:
    line = index.value_line(key_path, raw) or index.line_of(key_path)
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise ProjectsError(path, f"{_dot(key_path)}: path must be absolute or start with `~`: {raw}", line=line)
    if check_exists and not expanded.parent.is_dir():
        raise ProjectsError(path, f"folder does not exist: {expanded.parent}", line=line)
    return expanded


def _check_dir(
    raw: str,
    key_path: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
    *,
    check_exists: bool,
) -> Path:
    line = index.value_line(key_path, raw) or index.line_of(key_path)
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise ProjectsError(path, f"{_dot(key_path)}: path must be absolute or start with `~`: {raw}", line=line)
    if check_exists and not expanded.is_dir():
        raise ProjectsError(path, f"folder does not exist: {expanded}", line=line)
    return expanded


def _expect_str(value: Any, key_path: tuple[str, ...], index: _TomlLineIndex, path: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProjectsError(path, f"{_dot(key_path)}: expected a non-empty string", line=index.line_of(key_path))
    return value


def _parse_string_list(
    raw: Any,
    key_path: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
    *,
    unique: bool,
) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(v, str) and v.strip() for v in raw):
        raise ProjectsError(
            path,
            f"{_dot(key_path)}: expected a list of non-empty strings",
            line=index.line_of(key_path),
        )
    if unique:
        seen: dict[str, int | None] = {}
        for item in raw:
            if item in seen:
                second_line = index.value_line(key_path, item, occurrence=1) or index.line_of(key_path)
                first_line = seen[item]
                hint = f" (first at line {first_line})" if first_line is not None else ""
                raise ProjectsError(
                    path,
                    f"{_dot(key_path)}: '{item}' is used twice{hint}",
                    line=second_line,
                )
            seen[item] = index.value_line(key_path, item, occurrence=0) or index.line_of(key_path)
    return tuple(raw)


def _check_keys(
    table: dict[str, Any],
    allowed: tuple[str, ...],
    prefix: tuple[str, ...],
    index: _TomlLineIndex,
    path: Path,
) -> None:
    for key in table:
        if key not in allowed:
            where = _dot((*prefix, key))
            line = index.line_of((*prefix, key)) or index.line_of(prefix)
            known = ", ".join(allowed)
            raise ProjectsError(path, f"unknown key `{where}` (known keys: {known})", line=line)


def _dot(parts: tuple[str, ...]) -> str:
    return ".".join(parts)


def _split_dotted(header: str) -> tuple[str, ...]:
    """Split a TOML table header like `projects.marli.repos."my-repo"` into key segments."""
    parts: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    escape = False
    for ch in header.strip():
        if escape:
            cur.append(ch)
            escape = False
        elif quote is not None:
            if ch == "\\" and quote == '"':
                escape = True
            elif ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return tuple(parts)


def _unquote(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


class _TomlLineIndex:
    """Best-effort 1-based line lookup for TOML sections, keys, and string values."""

    def __init__(self, text: str) -> None:
        self._lines: dict[tuple[str, ...], int] = {}
        self._values: dict[tuple[tuple[str, ...], str], list[int]] = {}
        section: tuple[str, ...] = ()
        active_array_key: tuple[str, ...] | None = None
        bracket_depth = 0

        for lineno, raw_line in enumerate(text.splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue

            if active_array_key is not None:
                self._record_strings(active_array_key, raw_line, lineno)
                bracket_depth += _bracket_delta(raw_line)
                if bracket_depth <= 0:
                    active_array_key = None
                    bracket_depth = 0
                continue

            if match := _SECTION_RE.match(raw_line):
                section = _split_dotted(match.group(1))
                for depth in range(1, len(section) + 1):
                    self._lines.setdefault(section[:depth], lineno)
                self._lines[section] = lineno
                continue

            if match := _KEY_RE.match(raw_line):
                key = _unquote(match.group(1))
                rhs = match.group(2)
                full_key = (*section, key)
                self._lines.setdefault(full_key, lineno)
                self._record_strings(full_key, rhs, lineno)
                # Inline table keys like `{ board = "...", repo = "..." }`
                if rhs.lstrip().startswith("{"):
                    for sub_match in re.finditer(r"""("[^"]+"|'[^']+'|[A-Za-z0-9_-]+)\s*=\s*("[^"]*"|'[^']*')""", rhs):
                        sub_key = (*full_key, _unquote(sub_match.group(1)))
                        sub_val = _unquote(sub_match.group(2))
                        self._lines.setdefault(sub_key, lineno)
                        self._values.setdefault((sub_key, sub_val), []).append(lineno)
                delta = _bracket_delta(rhs)
                if delta > 0:
                    active_array_key = full_key
                    bracket_depth = delta

    def _record_strings(self, key_path: tuple[str, ...], text: str, lineno: int) -> None:
        code = _strip_comment(text)
        for m in _STRING_LITERAL.finditer(code):
            raw_val = m.group(1) if m.group(1) is not None else m.group(2)
            if m.group(1) is not None:
                try:
                    val = tomllib.loads(f'v = "{raw_val}"')["v"]
                except tomllib.TOMLDecodeError:
                    val = raw_val
            else:
                val = raw_val
            self._values.setdefault((key_path, val), []).append(lineno)

    def line_of(self, key_path: tuple[str, ...]) -> int | None:
        for depth in range(len(key_path), 0, -1):
            if (line := self._lines.get(key_path[:depth])) is not None:
                return line
        return None

    def value_line(self, key_path: tuple[str, ...], value: str, *, occurrence: int = 0) -> int | None:
        lines = self._values.get((key_path, value))
        if not lines:
            return None
        return lines[occurrence] if occurrence < len(lines) else lines[-1]


def _strip_comment(line: str) -> str:
    quote: str | None = None
    escape = False
    for idx, ch in enumerate(line):
        if escape:
            escape = False
        elif quote is not None:
            if ch == "\\" and quote == '"':
                escape = True
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _bracket_delta(line: str) -> int:
    code = _strip_comment(line)
    quote: str | None = None
    escape = False
    delta = 0
    for ch in code:
        if escape:
            escape = False
        elif quote is not None:
            if ch == "\\" and quote == '"':
                escape = True
            elif ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            delta += 1
        elif ch == "]":
            delta -= 1
    return delta
