"""The public API of dopflow for plugins: every protocol, model and helper an adapter builds against.

A task provider, workspace provider, runner adapter, sandbox provider or notifier imports from this
module only. Every other module of the `dopflow` package is private and may change in any release
without notice. `dopflow.testing` is the companion test kit: fake providers and runner adapter,
and the contract checks for `RunnerAdapter`, `TaskProvider` and `WorkspaceProvider`.

This API is provisional while dopflow is at 0.x: a minor release (`0.y.0`) may change it, and says
so in `CHANGELOG.md`. `CONTRACT_VERSION` versions the protocols; the registries refuse an adapter
built against another major version or a newer minor version (see `CONTRACT_VERSION`).

Each adapter kind and what it implements:

- task provider (`dopflow.task_providers`): `TaskProvider`, built through
  `from_workflow(wf: TaskProviderWorkflow, *, workflow_path, tasks_path, repo)`; it returns `Task`s
  and derives their `CanonicalStatus` through the workflow's `StatusRule`, and creates a task from
  a `TaskSpec` as a `CreatedTask`.
- workspace provider (`dopflow.workspace_providers`): `WorkspaceProvider`, built through
  `from_repo(repo)` (with the keyword `worktrees_root` for the directory of its lanes, when it
  keeps them in one); it hands out `Workspace`s and reports a `LaneRelease`, and may name the
  repository's main checkout through `main_checkout()`.
- runner adapter (`dopflow.harnesses`): `RunnerAdapter`, optionally `LogDecoder` and `LogReader`; it runs a
  `SessionRequest` into a `SessionResult` and may spawn its runner through `ProcessSpawner`. A prompt
  that `fits_one_argument` rejects (more than `MAX_ARGUMENT_BYTES`) reaches the runner another way,
  such as the spawner's `stdin`.
- sandbox provider (`dopflow.sandboxes`): `SandboxProvider`.
- notifier (`dopflow.notifiers`): `Notifier`, built without arguments and named in policy.yaml under
  `notifiers`; it receives `RoundStarted`, `UnitEnded`, `VerifyResults`, `RoundEnded` and `RunLanded`
  (`NotifierEvent`).

`read_only_git(args, cwd)` runs a git command that reads, such as a diff or a log, and starts no program
the git configuration names: a workspace provider shows a lane through it.

`resolve_runs_dir(repo, policy_path, *, project=None)` is the runs directory for `repo`: from the
project's entry in `~/.config/dop/projects.toml` when inside a listed project (or when `project` is
named), else `paths.runs` of the policy file. `load_projects`, `projects_path` and `resolve_project`
read and resolve `~/.config/dop/projects.toml` into `ProjectsCatalog`, `ProjectEntry`, `ProjectRepo`,
`ProjectYard` and `ResolvedProject` (raising `ProjectsError` on invalid files or unknown project names).
A companion that reads run journals finds them where `dop` writes them. A companion that
shows runs reads them through `read_wave`, `read_run`, `read_attempt_prompt` and `read_attempt_log`
(`dopflow.run_read`), which return the read models `WaveRead`, `RunRead`, `AttemptRead`,
`WorkflowRead` and `AttemptLog` and write nothing; `read_experiments(policy_path)` returns the
policy's experiments as `ExperimentRead`s, the arms of a run's tasks being in `RunRead.experiments`.
A companion that reports on runs reads a run's journal through `read_events` as event models
(`RunStartedEvent`, `NodeStartedEvent`, `NodeWaitingEvent`, `NodeCompletedEvent`, `NodeFailedEvent`,
`NodeCancelledEvent`, `UnitRunParkedEvent`, `UnitRunEndedEvent`, `RunCompletedEvent`, `RunClosedEvent`) and the data of
`dop report` through `read_report`; `run_is_live(runs_dir, run_id)` tells whether a process runs
that run now.
A companion that shows a workflow for review reads it through `read_workflow(path, policy_path)`, or
the workflow a run journaled through `read_journaled_workflow`, as a `WorkflowFileRead`: its
descriptions, its modules (`ModuleRead`) with their prompt templates, the outputs (`OutputRead`)
with the places that read them, what `dop validate` reports (`IssueRead`), what it reads of the task board
and writes to it (`BoardRead`, `TransitionRead`) and how the policy routes each agent module
(`ModuleRouteRead`).

The type aliases `AccessLevel`, `CanonicalStatus`, `CommitScope`, `DraftStatus`, `Verifier`, `EventCallback` and `LineCallback`
name the literal values and callbacks these protocols exchange.
"""

from __future__ import annotations

from typing import Any, Protocol

from dopflow.git_read import read_only_git
from dopflow.harnesses.base import (
    MAX_ARGUMENT_BYTES,
    TIER_EFFORTS,
    LineCallback,
    ProcessResult,
    ProcessSpawner,
    default_process_spawner,
    ended_by_cancel,
    fits_one_argument,
    tier_effort,
)
from dopflow.journal import (
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    RemoteRun,
    RunClosedEvent,
    RunCompletedEvent,
    RunStartedEvent,
    UnitRunEndedEvent,
    UnitRunParkedEvent,
)
from dopflow.paths import resolve_runs_dir
from dopflow.projects import (
    ProjectEntry,
    ProjectRepo,
    ProjectsCatalog,
    ProjectsError,
    ProjectYard,
    ResolvedProject,
    load_projects,
    projects_path,
    resolve_project,
)
from dopflow.protocols import (
    CONTRACT_VERSION,
    HUMAN_MARKER,
    AccessLevel,
    CanonicalStatus,
    ChecklistItem,
    CommitScope,
    CreatedTask,
    DoneTasks,
    DraftStatus,
    EventCallback,
    FileChange,
    LaneDiff,
    LaneRelease,
    LogDecoder,
    LogReader,
    LogStep,
    Notifier,
    NotifierEvent,
    RateWindow,
    RoundEnded,
    RoundStarted,
    RunLanded,
    RunnerAdapter,
    SandboxProvider,
    SessionRequest,
    SessionResult,
    SessionStats,
    SessionStatsReader,
    StatusRule,
    Task,
    TaskProvider,
    TaskSpec,
    TokenUsage,
    UnitEnded,
    Verifier,
    VerifyResults,
    Workspace,
    WorkspaceProvider,
    verifier_of,
)
from dopflow.run_read import (
    AccountRouteRead,
    AfterRouteRead,
    ArmRead,
    AttemptLog,
    AttemptRead,
    BoardRead,
    EdgeRead,
    EdgeTaken,
    ExperimentRead,
    IssueRead,
    ModuleRead,
    ModuleRouteRead,
    OutputDeclRead,
    OutputRead,
    OutputReaderRead,
    RetryOnExitRead,
    RunRead,
    StepRead,
    TierRouteRead,
    TransitionRead,
    UnitRead,
    WaveRead,
    WorkflowFileRead,
    WorkflowRead,
    read_attempt_log,
    read_attempt_prompt,
    read_events,
    read_experiments,
    read_journaled_workflow,
    read_report,
    read_run,
    read_wave,
    read_workflow,
    run_is_live,
)


class TaskProviderTasks(Protocol):
    """The `tasks:` block of `workflow.yaml`, as far as a task provider reads it."""

    @property
    def options(self) -> dict[str, Any]:
        """`tasks.options`: the provider's own options, validated by its `options_model`."""
        ...

    @property
    def blocked_label(self) -> str | None:
        """`tasks.blocked_label`: a task carrying this label reads as `blocked`."""
        ...


class TaskProviderWorkflow(Protocol):
    """The workflow a task provider's `from_workflow` hook receives, as far as it reads it."""

    @property
    def tasks(self) -> TaskProviderTasks:
        """The workflow's `tasks:` block."""
        ...

    def rules(self) -> StatusRule:
        """The status rule the workflow configures; a provider derives each task's canonical status with it."""
        ...


__all__ = [
    "CONTRACT_VERSION",
    "HUMAN_MARKER",
    "MAX_ARGUMENT_BYTES",
    "TIER_EFFORTS",
    "AccessLevel",
    "AccountRouteRead",
    "AfterRouteRead",
    "ArmRead",
    "AttemptLog",
    "AttemptRead",
    "BoardRead",
    "CanonicalStatus",
    "ChecklistItem",
    "CommitScope",
    "CreatedTask",
    "DoneTasks",
    "DraftStatus",
    "EdgeRead",
    "EdgeTaken",
    "EventCallback",
    "ExperimentRead",
    "FileChange",
    "IssueRead",
    "LaneDiff",
    "LaneRelease",
    "LineCallback",
    "LogDecoder",
    "LogReader",
    "LogStep",
    "ModuleRead",
    "ModuleRouteRead",
    "NodeCancelledEvent",
    "NodeCompletedEvent",
    "NodeFailedEvent",
    "NodeStartedEvent",
    "NodeWaitingEvent",
    "Notifier",
    "NotifierEvent",
    "OutputDeclRead",
    "OutputRead",
    "OutputReaderRead",
    "ProcessResult",
    "ProcessSpawner",
    "ProjectEntry",
    "ProjectRepo",
    "ProjectYard",
    "ProjectsCatalog",
    "ProjectsError",
    "RateWindow",
    "RemoteRun",
    "ResolvedProject",
    "RetryOnExitRead",
    "RoundEnded",
    "RoundStarted",
    "RunClosedEvent",
    "RunCompletedEvent",
    "RunLanded",
    "RunRead",
    "RunStartedEvent",
    "RunnerAdapter",
    "SandboxProvider",
    "SessionRequest",
    "SessionResult",
    "SessionStats",
    "SessionStatsReader",
    "StatusRule",
    "StepRead",
    "Task",
    "TaskProvider",
    "TaskProviderTasks",
    "TaskProviderWorkflow",
    "TaskSpec",
    "TierRouteRead",
    "TokenUsage",
    "TransitionRead",
    "UnitEnded",
    "UnitRead",
    "UnitRunEndedEvent",
    "UnitRunParkedEvent",
    "Verifier",
    "VerifyResults",
    "WaveRead",
    "WorkflowFileRead",
    "WorkflowRead",
    "Workspace",
    "WorkspaceProvider",
    "default_process_spawner",
    "ended_by_cancel",
    "fits_one_argument",
    "load_projects",
    "projects_path",
    "read_attempt_log",
    "read_attempt_prompt",
    "read_events",
    "read_experiments",
    "read_journaled_workflow",
    "read_only_git",
    "read_report",
    "read_run",
    "read_wave",
    "read_workflow",
    "resolve_project",
    "resolve_runs_dir",
    "run_is_live",
    "tier_effort",
    "verifier_of",
]
