# API

An adapter distribution builds against one module, `dopflow.plugin`, and imports nothing else of dopflow.
Every other module of the `dopflow` package is private and may change in any release without notice.
The API is provisional while dopflow is at `0.x`: a minor release may change it, and `CHANGELOG.md` says how.
`dopflow.testing` is the companion test kit: fake providers and runner adapter, and the contract checks for `RunnerAdapter`, `TaskProvider` and `WorkspaceProvider`.

`dopflow.plugin` defines the workflow view a task provider receives and re-exports the rest from five modules, rendered below from their docstrings:

- `dopflow.protocols`: the adapter protocols (including `StatusRule`), the models they exchange and `CONTRACT_VERSION`.
- `dopflow.harnesses.base`: what a runner adapter shares with dopflow's own harnesses: the process spawner and the tier-to-effort map.
- `dopflow.run_read`: read access to run directories and workflows for a companion that shows them, such as a web view of a wave or of a workflow under review.
- `dopflow.journal`: the event classes `read_events` returns, as far as a companion reads them.
- `dopflow.git_read`: the git call for reading that starts no program the git configuration names.

Import each of them from `dopflow.plugin`, never from the module that defines it.

::: dopflow.plugin
    options:
      members:
        - TaskProviderTasks
        - TaskProviderWorkflow

::: dopflow.protocols
    options:
      members:
        - CONTRACT_VERSION
        - HUMAN_MARKER
        - verifier_of
        - ChecklistItem
        - Task
        - TaskSpec
        - CreatedTask
        - DoneTasks
        - Workspace
        - FileChange
        - LaneDiff
        - RateWindow
        - SessionRequest
        - TokenUsage
        - SessionResult
        - Finding
        - Verdict
        - StatusRule
        - TaskProvider
        - LaneRelease
        - WorkspaceProvider
        - RunnerAdapter
        - LogDecoder
        - LogStep
        - LogReader
        - SessionStats
        - SessionStatsReader
        - SandboxProvider
        - Notifier
        - NotifierEvent
        - RoundStarted
        - UnitEnded
        - VerifyResults
        - RoundEnded
        - RunLanded

::: dopflow.harnesses.base
    options:
      members:
        - ended_by_cancel
        - TIER_EFFORTS
        - tier_effort
        - MAX_ARGUMENT_BYTES
        - fits_one_argument
        - ProcessResult
        - ProcessSpawner
        - default_process_spawner

::: dopflow.run_read
    options:
      members:
        - read_wave
        - read_run
        - read_events
        - read_report
        - run_is_live
        - read_attempt_prompt
        - read_attempt_log
        - read_experiments
        - read_workflow
        - read_journaled_workflow
        - WaveRead
        - UnitRead
        - RunRead
        - AttemptRead
        - EdgeTaken
        - WorkflowRead
        - StepRead
        - EdgeRead
        - AttemptLog
        - ExperimentRead
        - ArmRead
        - WorkflowFileRead
        - ModuleRead
        - RetryOnExitRead
        - OutputDeclRead
        - OutputRead
        - OutputReaderRead
        - IssueRead
        - BoardRead
        - TransitionRead
        - ModuleRouteRead
        - TierRouteRead
        - AccountRouteRead
        - AfterRouteRead

::: dopflow.journal
    options:
      members:
        - RunStartedEvent
        - NodeStartedEvent
        - NodeWaitingEvent
        - NodeCompletedEvent
        - NodeFailedEvent
        - NodeCancelledEvent
        - RemoteRun
        - UnitRunParkedEvent
        - UnitRunEndedEvent
        - RunCompletedEvent
        - RunClosedEvent

::: dopflow.git_read
    options:
      members:
        - read_only_git
