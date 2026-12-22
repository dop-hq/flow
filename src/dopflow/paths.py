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

import yaml
from pydantic import ValidationError

from dopflow.plugins import build_workspace_provider
from dopflow.schema import CHECKOUT_PLACEHOLDER, REPO_PLACEHOLDER, AuditSpec, PathsSpec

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


def main_checkout(repo: Path) -> Path:
    """What `{repo}` names for `repo`: the main checkout the workspace provider names, else `repo`
    itself (a provider that names none, or no provider for it)."""
    repo = repo.resolve()
    root = checkout_root(repo)
    try:
        provider = build_workspace_provider(root)
    except KeyError:
        return repo
    name = getattr(provider, "main_checkout", None)
    named = name() if callable(name) else None
    return named.resolve() if named is not None else repo


def checkout_root(repo: Path) -> Path:
    """What `{checkout}` names for `repo`: the root of the git checkout (worktree) `repo` lies in
    (the nearest ancestor holding a `.git` entry), else `repo` itself."""
    target = repo.resolve()
    cwd = target if target.is_dir() else target.parent
    if ".git" not in cwd.parts:
        for parent in (cwd, *cwd.parents):
            if (parent / ".git").exists():
                return parent
    return target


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


def resolve_runs_dir(repo: Path, policy_path: Path | None) -> Path:
    """The runs directory `paths.runs` of a policy file sets for a repository.

    Args:
        repo: The directory `dop` runs from; `{repo}` is its main checkout, else this directory.
        policy_path: The policy file, or None for the default `{repo}/.dopflow/runs`.

    Returns:
        The absolute runs directory, where `dop run` writes its journals.
    """
    return resolve_paths_runs(read_paths(policy_path), repo)


def resolve_worktrees_dir(repo: Path, policy_path: Path | None) -> Path:
    """The directory lanes are created in for `repo` under the policy file at `policy_path`."""
    return expand(read_paths(policy_path).worktrees, repo)


def resolve_feedback_path(repo: Path, policy_path: Path | None) -> Path:
    """The feedback file `paths.feedback` of the policy file sets for `repo`."""
    return expand(read_paths(policy_path).feedback, repo)


def resolve_findings_path(repo: Path, policy_path: Path | None) -> Path:
    """The residual findings triage file `paths.findings` of the policy file sets for `repo`."""
    return expand(read_paths(policy_path).findings, repo)


def resolve_evaluations_dir(repo: Path, policy_path: Path | None) -> Path:
    """The directory of evaluation reports and raw data `paths.evaluations` sets for `repo`."""
    return expand(read_paths(policy_path).evaluations, repo)


def resolve_expectations_dir(repo: Path, policy_path: Path | None) -> Path:
    """The directory of expectation files `paths.expectations` sets for `repo`."""
    return expand(read_paths(policy_path).expectations, repo)


def resolve_audit_dir(repo: Path, policy_path: Path | None) -> Path:
    """The directory of the skill audit CSVs `paths.audit` sets for `repo`."""
    return expand(read_paths(policy_path).audit, repo)


def resolve_audit_checks_dir(repo: Path, policy_path: Path | None) -> Path:
    """The directory of the audit check files `paths.audit_checks` sets for `repo`."""
    return expand(read_paths(policy_path).audit_checks, repo)


def resolve_all(repo: Path, policy_path: Path | None) -> dict[str, Path]:
    """Every place `paths:` sets for `repo`, by key: `runs`, `worktrees`, `feedback`, `findings`,
    `evaluations`, `expectations`, `audit`, `audit_checks`."""
    spec = read_paths(policy_path)
    return {key: expand(value, repo) for key, value in spec.model_dump().items()}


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
