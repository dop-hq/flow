"""The `paths:` setting of `policy.yaml`: where dopflow keeps its runtime directories, records and
versioned files.

`paths.runs`, `paths.worktrees`, `paths.feedback`, `paths.findings`, `paths.evaluations`,
`paths.expectations`, `paths.audit` and `paths.audit_checks` are machine-local (ADR-0001 P4). A value may contain
`{repo}`, the repository's main checkout as the workspace provider names it
(`WorkspaceProvider.main_checkout`, used by default for runtime state and records), or `{checkout}`,
the root of the git checkout (worktree) `dop` runs in (used by default for versioned files such as
`expectations`). Outside a git repository (or for a workspace provider that names no main checkout), either placeholder resolves to the directory `dop` runs from.
A value without a placeholder is absolute, `~`-relative, or relative to the directory `dop` runs
from.

Commands read the setting through `read_paths`, which parses only the `paths:` mapping: a command that
needs the runs directory does not validate accounts, routes or the rest of the policy.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from dopflow.plugins import BareRepositoryError, build_workspace_provider
from dopflow.plugins import checkout_root as checkout_root  # noqa: PLC0414
from dopflow.schema import CHECKOUT_PLACEHOLDER, REPO_PLACEHOLDER, AuditSpec, PathsSpec

if TYPE_CHECKING:
    from dopflow.projects import ResolvedProject

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
_KNOWN_PLACEHOLDERS = (REPO_PLACEHOLDER, CHECKOUT_PLACEHOLDER)


def read_paths(policy_path: Path | None) -> PathsSpec:
    """The `paths:` of the policy file at `policy_path`; the defaults without a file or a `paths:`.

    Raises:
        TypeError: The file is not a YAML mapping.
        ValueError: `paths:` holds an unknown key or a value that is no string.
    """
    if policy_path is None or not policy_path.is_file():
        return PathsSpec()
    data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    if data is None:
        return PathsSpec()
    if not isinstance(data, dict):
        raise TypeError(f"{policy_path}: expected a YAML mapping")
    section = data.get("paths")
    if section is None:
        return PathsSpec()
    try:
        return PathsSpec.model_validate(section)
    except ValidationError as exc:
        raise ValueError(f"{policy_path}: invalid paths: {exc}") from exc


def _git_main_checkout(repo: Path) -> Path:
    """Resolve a git checkout or linked worktree to its main checkout using `read_only_git`."""
    from dopflow.git_read import read_only_git

    if not repo.is_dir():
        return repo
    try:
        common = read_only_git(["rev-parse", "--git-common-dir"], repo)
    except OSError:
        return repo
    if common.returncode == 0:
        raw = common.stdout.decode("utf-8", errors="replace").strip()
        if raw:
            common_path = Path(raw)
            if not common_path.is_absolute():
                common_path = (repo / common_path).resolve()
            else:
                common_path = common_path.resolve()
            if common_path.name == ".git":
                return common_path.parent
    return repo


def main_checkout(repo: Path) -> Path:
    """What `{repo}` names for `repo`: the main checkout the workspace provider names, else the git
    main checkout (resolving subfolders and linked worktrees), else `repo` itself."""
    repo = repo.resolve()
    root = checkout_root(repo)
    try:
        provider = build_workspace_provider(root)
    except BareRepositoryError:
        return repo
    except KeyError:
        return _git_main_checkout(root)
    name = getattr(provider, "main_checkout", None)
    named = name() if callable(name) else None
    return named.resolve() if named is not None else repo


def expand(template: str, repo: Path) -> Path:
    """The directory `template` names for `repo`: `{repo}` replaced by its main checkout,
    `{checkout}` by the root of the checkout `repo` lies in, `~` by the home directory, a relative
    result read from `repo`.

    Raises:
        ValueError: `template` holds a placeholder other than `{repo}` and `{checkout}`.
    """
    for name in _PLACEHOLDER.findall(template):
        if f"{{{name}}}" not in _KNOWN_PLACEHOLDERS:
            raise ValueError(
                f"paths: unknown placeholder {{{name}}} in '{template}'; "
                f"only {REPO_PLACEHOLDER} and {CHECKOUT_PLACEHOLDER} are known"
            )
    if REPO_PLACEHOLDER in template:
        template = template.replace(REPO_PLACEHOLDER, str(main_checkout(repo)))
    if CHECKOUT_PLACEHOLDER in template:
        template = template.replace(CHECKOUT_PLACEHOLDER, str(checkout_root(repo)))
    path = Path(template).expanduser()
    return path if path.is_absolute() else repo.resolve() / path


def resolve_paths_runs(spec: PathsSpec, repo: Path) -> Path:
    """The runs directory `spec` sets for `repo`."""
    return expand(spec.runs, repo)


def _project_anchor(repo: Path, project: str | None) -> tuple[ResolvedProject | None, Path]:
    """Return `(resolved_project, anchor_repo)` for `repo` and optional `--project`."""
    from dopflow.projects import resolve_project

    resolved = resolve_project(repo, project_name=project)
    if resolved is None:
        return None, repo
    anchor = resolved.repo.path if resolved.repo is not None else resolved.project.folder
    return resolved, anchor


def resolve_runs_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The runs directory for `repo`: from `projects.toml` when inside a listed project (or when
    `project` is named), else `paths.runs` of the policy file.

    Args:
        repo: The directory `dop` runs from; `{repo}` is its main checkout, else this directory.
        policy_path: The policy file, or None for the default `{repo}/.dopflow/runs`.
        project: Optional project name from `projects.toml` (wins over `repo`).

    Returns:
        The absolute runs directory, where `dop run` writes its journals.
    """
    resolved, _ = _project_anchor(repo, project)
    if resolved is not None:
        return resolved.project.primary_runs_dir()
    return resolve_paths_runs(read_paths(policy_path), repo)


def resolve_worktrees_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The directory lanes are created in for `repo`: from `projects.toml` when in a listed project,
    else `paths.worktrees` of `policy_path`."""
    resolved, _ = _project_anchor(repo, project)
    if resolved is not None:
        return resolved.project.primary_lanes_dir()
    return expand(read_paths(policy_path).worktrees, repo)


def resolve_feedback_path(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The feedback file for `repo`: from `projects.toml` when configured, else `paths.feedback`."""
    resolved, anchor = _project_anchor(repo, project)
    if resolved is not None and (fb := resolved.project.feedback_path()) is not None:
        return fb
    return expand(read_paths(policy_path).feedback, anchor)


def resolve_findings_path(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The residual findings triage file for `repo`: from `projects.toml` when configured, else `paths.findings`."""
    resolved, anchor = _project_anchor(repo, project)
    if resolved is not None and resolved.project.findings is not None:
        return resolved.project.findings
    return expand(read_paths(policy_path).findings, anchor)


def resolve_evaluations_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The directory of evaluation reports and raw data for `repo`: from `projects.toml` when configured, else `paths.evaluations`."""
    resolved, anchor = _project_anchor(repo, project)
    if resolved is not None and resolved.project.evaluations is not None:
        return resolved.project.evaluations
    return expand(read_paths(policy_path).evaluations, anchor)


def resolve_expectations_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The directory of expectation files `paths.expectations` sets for `repo`."""
    _, anchor = _project_anchor(repo, project)
    return expand(read_paths(policy_path).expectations, anchor)


def resolve_audit_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The directory of the skill audit CSVs for `repo`: from `projects.toml` when configured, else `paths.audit`."""
    resolved, anchor = _project_anchor(repo, project)
    if resolved is not None and resolved.project.audit is not None:
        return resolved.project.audit
    return expand(read_paths(policy_path).audit, anchor)


def resolve_audit_checks_dir(repo: Path, policy_path: Path | None, *, project: str | None = None) -> Path:
    """The directory of the audit check files for `repo`: from `projects.toml` when configured, else `paths.audit_checks`."""
    resolved, anchor = _project_anchor(repo, project)
    if resolved is not None and resolved.project.audit_checks is not None:
        return resolved.project.audit_checks
    return expand(read_paths(policy_path).audit_checks, anchor)


def resolve_all(repo: Path, policy_path: Path | None, *, project: str | None = None) -> dict[str, Path]:
    """Every place resolved for `repo` (and optional `project`), by key: `runs`, `worktrees`, `feedback`,
    `findings`, `evaluations`, `expectations`, `audit`, `audit_checks`."""
    return {
        "runs": resolve_runs_dir(repo, policy_path, project=project),
        "worktrees": resolve_worktrees_dir(repo, policy_path, project=project),
        "feedback": resolve_feedback_path(repo, policy_path, project=project),
        "findings": resolve_findings_path(repo, policy_path, project=project),
        "evaluations": resolve_evaluations_dir(repo, policy_path, project=project),
        "expectations": resolve_expectations_dir(repo, policy_path, project=project),
        "audit": resolve_audit_dir(repo, policy_path, project=project),
        "audit_checks": resolve_audit_checks_dir(repo, policy_path, project=project),
    }


def runtime_suffixes(spec: PathsSpec) -> set[str]:
    """The repo-relative paths of the runtime directories `spec` sets inside the repository: a
    value that starts with `{repo}/` or `{checkout}/` gives what follows it; others lie outside and
    a relative path cannot reach them."""
    prefixes = (REPO_PLACEHOLDER + "/", CHECKOUT_PLACEHOLDER + "/")
    suffixes: set[str] = set()
    for value in (spec.runs, spec.worktrees):
        for prefix in prefixes:
            if value.startswith(prefix):
                suffixes.add(value[len(prefix) :].strip("/"))
                break
    return suffixes


def read_audit(policy_path: Path | None) -> AuditSpec:
    """The `audit:` of the policy file at `policy_path`; empty without a file or an `audit:`.

    Raises:
        TypeError: The file is not a YAML mapping.
        ValueError: `audit:` holds an unknown key or a value of the wrong type.
    """
    if policy_path is None or not policy_path.is_file():
        return AuditSpec()
    data = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    if data is None:
        return AuditSpec()
    if not isinstance(data, dict):
        raise TypeError(f"{policy_path}: expected a YAML mapping")
    section = data.get("audit")
    if section is None:
        return AuditSpec()
    try:
        return AuditSpec.model_validate(section)
    except ValidationError as exc:
        raise ValueError(f"{policy_path}: invalid audit: {exc}") from exc
