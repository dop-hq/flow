"""Task and workspace provider registries: the `dopflow.task_providers` and
`dopflow.workspace_providers` entry points.

A task provider class builds itself from the workflow through its constructor hook
`from_workflow(wf, *, workflow_path, tasks_path, repo)`, which returns None when the workflow
names no board it can find; `wf` is the `WorkflowSpec`, which a provider reads only as far as
`dopflow.plugin.TaskProviderWorkflow` describes it. A task provider that takes options declares `options_model`, a pydantic
model of `tasks.options`: the workflow schema validates `tasks.options` with it, so `dop validate`
rejects an unknown or invalid option, and a provider without it takes no options. A workspace
provider class builds itself for a repository through `from_repo(repo)`.

Every registry (these two, the harnesses and the sandboxes) passes what it loads through
`check_contract`, which refuses an adapter built against an incompatible `CONTRACT_VERSION`.
"""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from importlib.metadata import EntryPoint, PackageNotFoundError, entry_points, metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from dopflow.protocols import CONTRACT_VERSION

if TYPE_CHECKING:
    from pydantic import BaseModel

    from dopflow.plugin import TaskProviderWorkflow
    from dopflow.protocols import TaskProvider, WorkspaceProvider
    from dopflow.schema import WorkflowSpec

TASK_PROVIDER_GROUP = "dopflow.task_providers"
WORKSPACE_PROVIDER_GROUP = "dopflow.workspace_providers"

GIT_WORKSPACE = "git-worktree"
DIR_WORKSPACE = "dir"


class ContractMismatch(RuntimeError):
    """An adapter declares no contract version, or one this dopflow core cannot run."""


# (kind, name) -> the contract version of each adapter this process loaded, in load order
_LOADED: dict[tuple[str, str], str] = {}


def _parse_version(text: str) -> tuple[int, int] | None:
    major, dot, minor = text.partition(".")
    if not dot or not major.isdigit() or not minor.isdigit():
        return None
    return int(major), int(minor)


def contract_compatible(declared: str) -> bool:
    """Whether an adapter built against contract `declared` runs on this core: the same major
    version and a minor version no newer than the core's."""
    adapter = _parse_version(declared)
    core = _parse_version(CONTRACT_VERSION)
    assert core is not None
    return adapter is not None and adapter[0] == core[0] and adapter[1] <= core[1]


def check_contract(kind: str, name: str, adapter: object) -> str:
    """The contract version `adapter` (a class or factory) declares as `contract_version`;
    raises ContractMismatch, naming the adapter and both versions, when it declares none or one
    this core cannot run. Records the adapter for `loaded_adapters`."""
    declared = getattr(adapter, "contract_version", None)
    if not isinstance(declared, str):
        raise ContractMismatch(
            f"{kind} '{name}' declares no contract version; dopflow core is at contract "
            f"{CONTRACT_VERSION}; install a version of the adapter built for it"
        )
    if not contract_compatible(declared):
        raise ContractMismatch(
            f"{kind} '{name}' is built against contract {declared}, dopflow core is at contract "
            f"{CONTRACT_VERSION}; install a version of the adapter built for "
            f"{CONTRACT_VERSION.partition('.')[0]}.x, no newer than {CONTRACT_VERSION}"
        )
    _LOADED[(kind, name)] = declared
    return declared


def loaded_adapters() -> list[tuple[str, str, str]]:
    """`(kind, name, contract version)` of each adapter this process loaded, in load order."""
    return [(kind, name, version) for (kind, name), version in _LOADED.items()]


def _installed(group: str) -> dict[str, EntryPoint]:
    return {ep.name: ep for ep in entry_points(group=group)}


def available_task_providers() -> list[str]:
    """The names of the installed task providers, sorted."""
    return sorted(_installed(TASK_PROVIDER_GROUP))


def available_workspace_providers() -> list[str]:
    """The names of the installed workspace providers, sorted."""
    return sorted(_installed(WORKSPACE_PROVIDER_GROUP))


def _dopflow_extras() -> set[str]:
    """Extras the `dopflow` distribution declares in its metadata (excluding `all`)."""
    try:
        extras = metadata("dopflow").get_all("Provides-Extra") or []
    except PackageNotFoundError:
        return set()
    return {extra.lower().replace("_", "-") for extra in extras} - {"all"}


def missing_provider_message(
    kind: str, name: str, installed: Sequence[str], *, label: str = "installed"
) -> str:
    """Message when a plugin `name` of `kind` is not installed; names the extra when `dopflow` offers one."""
    base = f"unknown {kind} '{name}' ({label}: {', '.join(sorted(installed))})"
    extra = name.lower().replace("_", "-")
    if extra in _dopflow_extras():
        return f"{base}; install the extra `dopflow[{extra}]`"
    return base


def _load(group: str, name: str, kind: str) -> Any:
    installed = _installed(group)
    ep = installed.get(name)
    if ep is None:
        raise KeyError(missing_provider_message(kind, name, list(installed)))
    loaded = ep.load()
    check_contract(kind, name, loaded)
    return loaded


def task_provider_options_model(name: str) -> type[BaseModel] | None:
    """The model the task provider `name` validates `tasks.options` with; None when it takes no options."""
    return getattr(_load(TASK_PROVIDER_GROUP, name, "task provider"), "options_model", None)


def build_task_provider(
    wf: WorkflowSpec, *, workflow_path: Path, tasks_path: Path | None, repo: Path
) -> TaskProvider | None:
    """The task provider `tasks.provider` names, built from the workflow; None without a board."""
    cls = _load(TASK_PROVIDER_GROUP, wf.tasks.provider, "task provider")
    workflow: TaskProviderWorkflow = wf  # the part of the workflow a provider may read
    return cast(
        "TaskProvider | None",
        cls.from_workflow(workflow, workflow_path=workflow_path, tasks_path=tasks_path, repo=repo),
    )


def workspace_provider_name(repo: Path) -> str:
    """`git-worktree` inside a git repository, `dir` otherwise."""
    return GIT_WORKSPACE if (repo / ".git").exists() else DIR_WORKSPACE


def build_workspace_provider(repo: Path, *, worktrees_root: Path | None = None) -> WorkspaceProvider:
    """The workspace provider for `repo` (see `workspace_provider_name`). `worktrees_root` is the
    directory its lanes live in; a provider whose `from_repo` takes no `worktrees_root` keeps its own."""
    cls = _load(WORKSPACE_PROVIDER_GROUP, workspace_provider_name(repo), "workspace provider")
    if worktrees_root is not None and "worktrees_root" in inspect.signature(cls.from_repo).parameters:
        return cast("WorkspaceProvider", cls.from_repo(repo, worktrees_root=worktrees_root))
    return cast("WorkspaceProvider", cls.from_repo(repo))
