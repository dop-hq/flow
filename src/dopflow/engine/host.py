"""`EngineHost`: what the mixins of `StepEngine` read from the engine and call on it.

Each mixin holds one job of the engine and reaches into the others through `self`. This base
declares, for the type checker only, the attributes `StepEngine.__init__` sets and the methods
one mixin calls on another; at run time it is an empty class."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Self

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from dopflow.actor import Actor
    from dopflow.choices import HarnessSwitchMode, PoolIntake, PoolOrder
    from dopflow.engine.agent import HarnessFactory
    from dopflow.engine.core import RunOutcome
    from dopflow.engine.locks import Hold, TrackedLock
    from dopflow.engine.nodes import ExecRunner, MovedHeads, WorkspaceState
    from dopflow.engine.routing import NodeStart, SleepFn
    from dopflow.engine.run_state import BoardReplay, LiveRun, UnitLink, WaveInfo
    from dopflow.engine.silence import SilenceClock
    from dopflow.journal import (
        ConfigChange,
        EventJournal,
        ExecutionRecord,
        JournalEvent,
        LockKind,
        OwedTransition,
        RunBase,
        RunStartedEvent,
        StickyRoute,
    )
    from dopflow.protocols import (
        CommitScope,
        Notifier,
        RouteRequest,
        RunnerAdapter,
        SandboxProvider,
        SessionResult,
        Task,
        TaskProvider,
        Workspace,
        WorkspaceProvider,
    )
    from dopflow.routing import PolicyRouter
    from dopflow.rules import IntakeFilter, Rules
    from dopflow.schema import ModuleSpec, StepSpec, TaskEvent, WorkflowSpec
    from dopflow.slots import MachineSlots
    from dopflow.terminal import Terminal


class EngineHost:
    """The engine as its mixins see it; `StepEngine` provides every name declared here."""

    if TYPE_CHECKING:
        workflow: WorkflowSpec
        rules: Rules
        workflow_dir: Path
        router: PolicyRouter | None
        policy_path: Path | None
        tasks: TaskProvider | None
        workspace: WorkspaceProvider | None
        harness_factory: HarnessFactory
        exec_runner: ExecRunner
        sleep_fn: SleepFn
        base_ref: str
        harness_override: str | None
        on_harness_switch: HarnessSwitchMode | None
        order: PoolOrder | None
        intake_mode: PoolIntake | None
        intake_filters: tuple[IntakeFilter, ...]
        concurrency: int | None
        sandbox: SandboxProvider | None
        notifiers: list[Notifier]
        runs_dir: Path
        withheld: list[str] | None
        read_only: str | None
        terminal: Terminal
        silent_step_after_min: int
        silence_clock: SilenceClock
        _harnesses: dict[str, RunnerAdapter]
        accept_changes: bool
        lock_counts: dict[str, int]
        slots: MachineSlots | None
        _locks: dict[str, TrackedLock]
        _land_locks: dict[tuple[Path | None, str], TrackedLock]
        _board_lock: threading.Lock
        _wave_by_run: dict[str, WaveInfo]
        _unit_by_run: dict[str, tuple[str, list[str]]]
        _unit_members_by_run: dict[str, list[Task]]
        _package_by_run: dict[str, list[Task]]
        _unit_flows_by_run: dict[str, dict[str, str]]

        def _watching_silence(
            self, journal: EventJournal, *, nid: str, step_id: str, task_id: str, attempt: int, log_path: Path
        ) -> AbstractAsyncContextManager[None]: ...
        def default_harness(self) -> str: ...
        def _get_harness(self, name: str) -> RunnerAdapter: ...
        def actor(self) -> Actor | None: ...
        def _continuing(self, journal: EventJournal) -> Self: ...
        def _with_intake(self, intake_filters: tuple[IntakeFilter, ...]) -> Self: ...
        def _commit_board(self, reason: str, *, scope: CommitScope = "run") -> None: ...
        def _module_fingerprint(
            self,
            mod: ModuleSpec,
            *,
            cwd: Path | None = None,
            prompt_ref: str | None = None,
            resume_prompt_ref: str | None = None,
        ) -> str: ...
        def _resume_changes(
            self, events: list[JournalEvent], *, task: Task | None, lane: str, base: str
        ) -> list[ConfigChange]: ...
        def _accept_command(self, *, only_task: str | None, wave: bool) -> str: ...
        def _read_task(self, task_id: str) -> Task: ...

        def _context(
            self,
            task: Task,
            *,
            fresh: bool,
            outputs: dict[str, Any],
            journal: EventJournal,
            ws: Workspace | None = None,
            attempt: tuple[str, int] | None = None,
            node: tuple[str, ModuleSpec] | None = None,
            reruns: Sequence[int] = (),
            lane_ws: Workspace | None = None,
        ) -> dict[str, Any]: ...

        def _pass_task_ids(self, journal: EventJournal, task: Task) -> str: ...

        def _snapshot_modules(self, ctx: dict[str, Any], cwd: Path) -> set[str]: ...

        def _resolve_prompt(self, mod: ModuleSpec, ctx: dict[str, Any], cwd: Path, *, resume: bool = False) -> str: ...

        def _workspace_state(self, ws: Workspace) -> WorkspaceState: ...

        def _heads(self, ws: Workspace, mod: ModuleSpec) -> tuple[str | None, str | None]: ...

        def _moved_heads_or_error(
            self, ws: Workspace, mod: ModuleSpec, before: tuple[str | None, str | None]
        ) -> tuple[MovedHeads, str | None]: ...

        def _cost_pair(self, route: StickyRoute, res: SessionResult) -> tuple[float | None, float | None]: ...

        async def _continue_after_limit(
            self,
            route: StickyRoute,
            route_req: RouteRequest,
            *,
            res: SessionResult,
            resets_at: int | None,
            retry: int,
            duration_ms: int,
            nid: str,
            task: Task,
            restart: Callable[[StickyRoute], None],
            journal: EventJournal,
        ) -> tuple[Literal["continue", "takeover", "restart"], StickyRoute]: ...

        async def _switch_blocked_sticky(
            self,
            route: StickyRoute,
            route_req: RouteRequest,
            *,
            nid: str,
            task: Task,
            restart: Callable[[StickyRoute], None],
            journal: EventJournal,
        ) -> tuple[Literal["takeover", "restart"], StickyRoute] | None: ...

        def _restart_workspace(
            self,
            route: StickyRoute,
            start: NodeStart,
            *,
            access: str,
            nid: str,
            task_id: str,
            ws: Workspace,
            journal: EventJournal,
        ) -> None: ...

        async def _wait_for_sticky_account(
            self,
            account_name: str,
            *,
            nid: str,
            task_id: str,
            journal: EventJournal,
            announced: bool = False,
            blocked_route: StickyRoute | None = None,
        ) -> None: ...

        async def _pick_route(
            self,
            req: RouteRequest,
            *,
            nid: str,
            task_id: str,
            journal: EventJournal,
            fail_when_blocked: bool = False,
        ) -> StickyRoute: ...

        def _settle_loop_ends(self, run: LiveRun) -> None: ...

        async def _execute_module(
            self,
            run: LiveRun,
            *,
            flow_name: str,
            step_id: str,
            module_name: str,
            mod: ModuleSpec,
            lock: str | None = None,
        ) -> tuple[bool, dict[str, Any], str | None]: ...

        async def _run_flow(self, run: LiveRun, *, flow_name: str) -> None: ...

        async def _run_agent(
            self,
            run: LiveRun,
            *,
            flow_name: str,
            step_id: str,
            module_name: str,
            mod: ModuleSpec,
            interrupted_rec: ExecutionRecord | None,
            attempt: int,
            lane_ws: Workspace | None = None,
        ) -> tuple[bool, dict[str, Any], str | None]: ...

        def _post_attempt_comment(
            self,
            run: LiveRun,
            *,
            step_id: str,
            module_name: str,
            nid: str,
            attempt: int,
            attempt_outputs: dict[str, Any],
        ) -> None: ...

        async def run(
            self, *, only_task: str, run_id: str | None = None, unit: UnitLink | None = None, resume: bool = False
        ) -> RunOutcome: ...

        def _apply_task_transition(
            self,
            event: TaskEvent,
            task: Task,
            ctx: dict[str, Any],
            *,
            journal: EventJournal,
            note: str,
            owner: str | None = None,
            reason: str = "",
            kind: str = "",
            findings: list[Any] | None = None,
            replay: BoardReplay | None = None,
        ) -> None: ...

        def reconcile_board(self) -> int: ...

        def _configured(self, owed: OwedTransition) -> bool: ...

        def _try_owed(
            self,
            owed: OwedTransition,
            task: Task,
            journal: EventJournal,
            outputs: dict[str, Any],
            *,
            fresh: bool,
            wave: WaveInfo | None = None,
            replay: BoardReplay | None = None,
        ) -> str | None: ...

        def _journal_listener(self) -> Callable[[JournalEvent], None]: ...

        def _read_board_again(self) -> None: ...

        def _head_of(self, ws: Workspace) -> str | None: ...

        def _render_land_branch(self, ctx: dict[str, Any]) -> str | None: ...

        def _acquire_land_branch(self, branch: str, base_ref: str) -> Workspace: ...

        def _resolved_base(self, ws: Workspace) -> RunBase: ...

        def _journaled_base(self, first: RunStartedEvent | None) -> RunBase | None: ...

        def _base_gone(self, base: RunBase) -> bool: ...

        def _require_landing_target(self, run: LiveRun, nid: str, *, writes: bool) -> None: ...

        def _land_tip(self, run: LiveRun) -> str | None: ...

        def _land_turn(self, run: LiveRun, *, flow_name: str) -> AbstractAsyncContextManager[Hold]: ...
        def _holding(
            self, lock: TrackedLock, run: LiveRun, *, kind: LockKind, name: str, node_id: str
        ) -> AbstractAsyncContextManager[Hold]: ...

        def _notify_round_started(self, journal: EventJournal, units: list[str]) -> None: ...

        def _notify_round_ended(
            self, run: LiveRun, *, ok: bool, landed: bool, error: str | None, units: list[str]
        ) -> None: ...

        def _notify_unit_ended(
            self,
            journal: EventJournal,
            repo: Path,
            *,
            round_id: str | None,
            unit_id: str,
            run_id: str | None,
            status: str,
            landed: bool,
            error: str | None,
        ) -> None: ...

        def _notify_run_ended(
            self,
            run: LiveRun,
            *,
            ok: bool,
            landed: bool,
            error: str | None,
            status: str,
            outputs: dict[str, Any],
            tip: str | None,
        ) -> None: ...

        def _drop_foreign_commits(self, ws: Workspace, unit_id: str, journal: EventJournal) -> str | None: ...

        def _replayed_commit(self, ws: Workspace, journal: EventJournal, commit: str) -> bool: ...

        def _warn_landed_dirty(self, run: LiveRun) -> None: ...

        def _land_reached_base(self, events: list[JournalEvent]) -> bool: ...

        def _release_lane(
            self, task: Task, ws: Workspace, journal: EventJournal, *, ok: bool, landed: bool, parked: bool = False
        ) -> None: ...

        async def _run_pool(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> None: ...
