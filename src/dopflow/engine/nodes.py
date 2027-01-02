"""Node execution: replay of journaled attempts, locks, disposable checkouts, exec nodes and their
logs, snapshots."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from dopflow.engine.context import parse_requires, render_template
from dopflow.engine.errors import _RunParked
from dopflow.engine.exec_meta import (
    EXEC_META_FILE_ENV,
    ExecReport,
    combine_reports,
    read_exec_report,
)
from dopflow.engine.host import EngineHost
from dopflow.engine.locks import Hold, TrackedLock
from dopflow.engine.node_outputs import _absent, _outputs_or_error
from dopflow.engine.run_files import _lane_readable, _node_tmp_dir, _safe_filename
from dopflow.engine.run_state import LiveRun
from dopflow.engine.silence import heard_output, watching
from dopflow.findings import settle_or_error
from dopflow.journal import (
    CommitSize,
    EventJournal,
    ExecutionRecord,
    LockAcquiredEvent,
    LockHolder,
    LockKind,
    LockWaitingEvent,
    NodeCancelledEvent,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeSkippedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    SnapshotTakenEvent,
    StepSilentEvent,
    epoch_utc,
    node_key,
)
from dopflow.lane_env import lane_environment
from dopflow.processes import (
    read_into,
    read_until_exit,
    start_group,
    start_in_dop_group,
    wait_or_end,
)
from dopflow.protocols import SandboxProvider, Task, Workspace
from dopflow.sandboxes import (
    NO_SANDBOX,
    confining,
    disposable,
    makes_copies,
    withheld_credentials,
    workspace_name,
)
from dopflow.schema import ModuleSpec
from dopflow.slots import RUN_ENV


@dataclass(frozen=True)
class ExecResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


ExecRunner = Callable[..., Awaitable[ExecResult]]
"""`(cmd, cwd, env)`; called with `withhold_credentials=<variables>` when credentials are isolated,
and with `interactive=True` when the command gets the terminal."""


async def default_exec_runner(
    cmd: str,
    cwd: Path,
    env: dict[str, str],
    *,
    withhold_credentials: list[str] | None = None,
    interactive: bool = False,
) -> ExecResult:
    """Run `cmd` with stdin closed and both streams captured; `interactive` hands it dopflow's own
    stdin, stdout and stderr instead, so its streams come back empty.

    A captured command runs in a process group of its own, which ends when the command does or is
    cancelled: what it left running is ended, and the streams hold what was written until then.
    An interactive command stays in dopflow's process group: a cancel ends the command and every
    process running below it, after a Ctrl-C once they had the grace to end by themselves, and one
    whose parent has exited runs on, as when the command does."""
    stream = None if interactive else asyncio.subprocess.PIPE
    start = asyncio.create_subprocess_shell(
        cmd,
        cwd=str(cwd),
        env=lane_environment(env, withhold_credentials=withhold_credentials),
        stdin=None if interactive else asyncio.subprocess.DEVNULL,
        stdout=stream,
        stderr=stream,
        start_new_session=not interactive,  # an interactive command needs the terminal's session
    )
    proc = await (start_in_dop_group(start) if interactive else start_group(start))
    out, err = bytearray(), bytearray()
    if interactive:
        await wait_or_end(proc)
    else:
        assert proc.stdout is not None and proc.stderr is not None
        await read_until_exit(
            proc, read_into(proc.stdout, out, heard=heard_output), read_into(proc.stderr, err, heard=heard_output)
        )
    return ExecResult(
        returncode=proc.returncode or 0,
        stdout=out.decode("utf-8", errors="replace"),
        stderr=err.decode("utf-8", errors="replace"),
    )


def _deprecated_env(task_id: str) -> dict[str, str]:
    """`DOP_UNIT_ID`, the deprecated name of `DOP_TASK_ID`, for commands written against it."""
    return {"DOP_UNIT_ID": task_id}


def _enforcement(
    mod: ModuleSpec, sandbox: SandboxProvider | None, withheld: list[str] | None, lane_ws: Workspace | None
) -> dict[str, Any]:
    """The `node_started` fields of the enforcement a node runs under: its access level, the
    `confining()` provider (or `none`), whether `withheld_credentials()` strips its credentials and
    whether it runs in a disposable checkout (`lane_ws` is the lane it was copied from)."""
    return {
        "access": mod.access,
        "sandbox": sandbox.name if sandbox is not None else NO_SANDBOX,
        "credentials_withheld": withheld is not None,
        "checkout": "disposable" if lane_ws is not None else None,
    }


def _append_log(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _exec_log_header(path: Path, cmd: str, run_cmd: str) -> None:
    """Start one exec attempt's log, before the command runs: the rendered command, and the line it
    runs as when a sandbox wraps it. A rerun of the same attempt appends to the file."""
    lines = [f"$ {cmd}"]
    if run_cmd != cmd:
        lines.append(f"# ran as: {run_cmd}")
    _append_log(path, lines)


def _exec_log_result(path: Path, res: ExecResult) -> None:
    """End one exec attempt's log: each stream's lines marked, then the exit code.

    The runner hands both streams over whole, so stdout's lines come before stderr's.
    """
    lines: list[str] = []
    for stream, text in (("stdout", res.stdout), ("stderr", res.stderr)):
        lines += [f"[{stream}] {line}" for line in text.splitlines()]
    lines.append(f"exit {res.returncode}")
    _append_log(path, lines)


def _deliver(outputs: dict[str, Any], delivered: dict[str, Any], absent: list[str]) -> None:
    """Take one attempt's outputs into the run's latest values: `absent` (the optional outputs it
    left out) are removed, so an earlier attempt's value no longer reads as the latest."""
    for key in absent:
        outputs.pop(key, None)
    outputs.update(delivered)


def _exec_error(res: ExecResult) -> str:
    """Error text of a failed exec: both streams, stderr first, so noise on one cannot hide the failure."""
    out, err = res.stdout.strip(), res.stderr.strip()
    if out and err:
        # stdout last: tail truncation then keeps the test report, not the warnings before it
        return f"[stderr]\n{err}\n[stdout]\n{out}"
    return out or err or f"exit {res.returncode}"


class MovedHeads(TypedDict, total=False):
    """The `head` and `base_head` fields of a node's completion, each one only when the node moved it,
    and `commit_size` when the node added commits on top of the HEAD it started on."""

    head: str
    base_head: str
    commit_size: CommitSize


class WorkspaceState(TypedDict):
    """The `head` and `dirty` fields of a node's start, each None when the workspace provider cannot tell."""

    head: str | None
    dirty: bool | None


class NodeMixin(EngineHost):
    """How a `StepEngine` executes one node: replay, lock, checkout, exec command, snapshots.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _snapshot(self, run: LiveRun, *, nid: str, module_name: str, attempt: int) -> None:
        """Keep the workspace state at the end of a node attempt, when the workspace provider can."""
        snapshot = getattr(self.workspace, "snapshot", None)
        if snapshot is None:
            return
        task, ws, journal = run.task, run.ws, run.journal
        ctx = self._context(task, fresh=run.fresh, outputs=run.outputs, journal=journal, ws=ws)
        if module_name not in self._snapshot_modules(ctx, ws.path):
            return
        ref = snapshot(ws, f"{journal.run_id}/{task.id}/{nid}-{attempt}")
        if ref:
            journal.append(
                SnapshotTakenEvent(node_id=nid, task_id=task.id, module=module_name, attempt=attempt, ref=ref)
            )

    def _take_up(
        self,
        run: LiveRun,
        rec: ExecutionRecord,
        *,
        attempt: int,
        mod: ModuleSpec | None,
        outputs: dict[str, Any],
    ) -> None:
        """Leave the route, account history and session of the journaled execution's node as that
        attempt did. `outputs` are the latest values as that attempt started, which its `requires`
        reads, and `mod` is None when the workflow no longer declares its module."""
        nid = rec.node_id
        nkey = node_key(nid, run.task.id)
        if rec.route is not None:
            run.bind_route(nkey, rec.route)
            if mod is not None and mod.type == "agent":
                ctx = self._context(
                    run.task,
                    fresh=run.fresh,
                    outputs=outputs,
                    journal=run.journal,
                    ws=run.ws,
                    attempt=(nid.rpartition("/")[2], attempt),
                    node=(nid, mod),
                    reruns=run.replay.rerun_attempts(nkey, attempt),
                )
                kind, _ = parse_requires(mod.requires, ctx, default_tier=run.task.tier)
                run.record_account(kind, rec.route.account)
        if rec.new_session:
            run.live_sessions.pop(nkey, None)
        if rec.session_id:
            run.live_sessions[nkey] = rec.session_id

    async def _execute_module(
        self,
        run: LiveRun,
        *,
        flow_name: str,
        step_id: str,
        module_name: str,
        mod: ModuleSpec,
        lock: str | None = None,
    ) -> tuple[bool, dict[str, Any], str | None]:
        """Run one attempt of a node, or replay it from the journal, and return `(ok, outputs, error)`.

        The attempt's outputs also go into `outputs`, the run's latest value per declared output: a
        delivered one replaces the earlier value, and an optional one the attempt left out (`absent`)
        is removed, live as on replay."""
        nid = f"{flow_name}/{step_id}"
        nkey = node_key(nid, run.task.id)

        # Per park, the latest values as the run that ended in it saw them; the run itself takes no
        # superseded output. An execution sees the outputs of the earlier ones that the same park or
        # a later one superseded first.
        views = [dict(run.outputs) for _ in run.replay.parks]

        def pass_superseded(key: str, attempt: int, rec: ExecutionRecord) -> None:
            mod = self.workflow.modules.get(rec.module or "")
            first = next(n for n, members in enumerate(run.replay.parks) if (key, attempt) in members)
            self._take_up(run, rec, attempt=attempt, mod=mod, outputs=views[first])
            for view in views[: first + 1]:
                _deliver(view, rec.outputs, rec.absent)
            run.edge_sessions.pop(key, None)  # that attempt has taken the edge's `session`

        attempt, rec = run.next_execution(nkey, passed=pass_superseded)

        # Replay check: if this execution already terminated in the journal, skip it.
        interrupted_rec: ExecutionRecord | None = None
        if rec is not None:
            self._take_up(run, rec, attempt=attempt, mod=mod, outputs=run.outputs)
            if rec.terminal is not None:
                run.edge_sessions.pop(nkey, None)  # this attempt has taken the edge's `session`
                # a journaled attempt whose comment a stopped run did not post yet posts it now
                self._post_attempt_comment(
                    run, step_id=step_id, module_name=module_name, nid=nid, attempt=attempt, attempt_outputs=rec.outputs
                )
                _deliver(run.outputs, rec.outputs, rec.absent)
            if rec.terminal == "completed":
                return True, dict(rec.outputs), None
            if rec.terminal == "failed":
                return False, dict(rec.outputs), rec.error
            # an attempt interrupted before any session of it started runs like one never started
            interrupted_rec = rec if rec.route is not None else None

        self._settle_loop_ends(run)  # the node runs live: the walk is past what it replays
        if run.land_hold is not None:
            run.land_hold.at(nid)
        lock_name = lock or mod.lock
        if lock_name:
            named = self._locks.get(lock_name)
            if named is None:
                # a lock the policy lists counts over every process; any other belongs to this one
                shared = None
                if self.slots is not None and lock_name in self.lock_counts:
                    shared = (self.slots, lock_name)
                named = TrackedLock(self.lock_counts.get(lock_name, 1), shared=shared)
                self._locks[lock_name] = named
            held: Any = self._holding(named, run, kind="lock", name=lock_name, node_id=nid)
        else:
            held = contextlib.nullcontext()
        async with held:
            # a `base-write` node writes the base checkout, and so may a land flow node that names it
            writes = mod.access == "base-write" or (run.landing and "base.dir" in (mod.cmd or mod.prompt or ""))
            if run.landing_base is not None and (writes or run.landing):
                self._require_landing_target(run, nid, writes=writes)
            result = await self._dispatch_module(
                run,
                flow_name=flow_name,
                step_id=step_id,
                module_name=module_name,
                mod=mod,
                interrupted_rec=interrupted_rec,
                attempt=attempt,
            )
        self._snapshot(run, nid=nid, module_name=module_name, attempt=attempt)
        self._carry_snapshots(run, nid=nid, attempt=attempt)
        self._post_attempt_comment(
            run, step_id=step_id, module_name=module_name, nid=nid, attempt=attempt, attempt_outputs=result[1]
        )
        _deliver(run.outputs, result[1], run.journal.absent(nid, run.task.id))
        return result

    def _holding(
        self, lock: TrackedLock, run: LiveRun, *, kind: LockKind, name: str, node_id: str
    ) -> AbstractAsyncContextManager[Hold]:
        """Hold `lock` for `run` at `node_id`, journaling a wait for it and the wait's end. A landing
        (`land`) names no node as holder until it is at one."""
        journal, task_id = run.journal, run.task.id

        def waiting(holders: list[LockHolder]) -> None:
            journal.append(
                LockWaitingEvent(node_id=node_id, task_id=task_id, kind=kind, lock=name, holders=holders)
            )

        def acquired() -> None:
            journal.append(LockAcquiredEvent(node_id=node_id, task_id=task_id, kind=kind, lock=name))

        holder = LockHolder(run_id=journal.run_id, task_id=task_id, node_id=None if kind == "land" else node_id)
        return lock.hold(holder, waiting=waiting, acquired=acquired)

    def _carry_snapshots(self, run: LiveRun, *, nid: str, attempt: int) -> None:
        """After a node that moved the lane onto a new base (a rebase), carry each module's last
        snapshot onto that base, when the workspace provider can: a later diff against it then
        shows the lane's own change, not the base's."""
        carry = getattr(self.workspace, "carry_snapshot", None)
        if carry is None or not _lane_readable(run.ws.path):
            return
        task, journal = run.task, run.journal
        for module, refs in journal.snapshots(task.id).items():
            if not refs:
                continue
            ref = carry(run.ws, refs[-1], f"{journal.run_id}/{task.id}/{module}-onto-base-after-{nid}-{attempt}")
            if ref:
                journal.append(
                    SnapshotTakenEvent(node_id=nid, task_id=task.id, module=module, attempt=attempt, ref=ref)
                )

    def _dirty(self, ws: Workspace) -> bool | None:
        """Whether `ws` holds uncommitted changes, read through the workspace provider's optional `dirty`."""
        dirty = getattr(self.workspace, "dirty", None)
        return dirty(ws) if dirty is not None and _lane_readable(ws.path) else None

    def _workspace_state(self, ws: Workspace) -> WorkspaceState:
        """The workspace's `head` and `dirty` fields for `node_started`."""
        head = getattr(self.workspace, "head", None)
        return {
            "head": head(ws) if head is not None and _lane_readable(ws.path) else None,
            "dirty": self._dirty(ws),
        }

    def _heads(self, ws: Workspace, mod: ModuleSpec) -> tuple[str | None, str | None]:
        """The workspace's HEAD and, for a node that writes the base checkout (`access: base-write`),
        the base checkout's HEAD, both read through the workspace provider."""
        head = getattr(self.workspace, "head", None)
        if head is None or not _lane_readable(ws.path):
            return None, None
        base = None
        if mod.access == "base-write" and ws.base_dir is not None:
            base = head(ws.model_copy(update={"path": ws.base_dir}))
        return head(ws), base

    def _moved_heads(self, ws: Workspace, mod: ModuleSpec, before: tuple[str | None, str | None]) -> MovedHeads:
        """The `head` and `base_head` fields of a node's completion: each HEAD the node moved."""
        after = self._heads(ws, mod)
        moved: MovedHeads = {}
        if after[0] is not None and after[0] != before[0]:
            moved["head"] = after[0]
            size = self._commit_size(ws, before[0], after[0])
            if size is not None:
                moved["commit_size"] = size
        if after[1] is not None and after[1] != before[1]:
            moved["base_head"] = after[1]
        return moved

    def _moved_heads_or_error(
        self, ws: Workspace, mod: ModuleSpec, before: tuple[str | None, str | None]
    ) -> tuple[MovedHeads, str | None]:
        """`_moved_heads` of the lane `ws` after a node that succeeded, or the error that fails the
        node: its lane is gone, or cannot be read."""
        if not _lane_readable(ws.path):
            return {}, f"the lane {ws.path} is gone or unreadable after the node ran"
        try:
            return self._moved_heads(ws, mod, before), None
        except (OSError, RuntimeError) as exc:  # a `GitError` is a RuntimeError
            return {}, f"could not read the lane {ws.path} after the node ran: {exc}"

    def _commit_size(self, ws: Workspace, since: str | None, head: str) -> CommitSize | None:
        """The size of the commits from `since` to `head`, read now: a later rebase replaces them,
        and git may drop the replaced ones. None without a start HEAD, when `head` does not build
        on `since`, or when the workspace provider has no `commit_stats` or cannot tell."""
        stats_of = getattr(self.workspace, "commit_stats", None)
        if since is None or stats_of is None:
            return None
        stats = stats_of(ws, since, head)
        if stats is None:
            return None
        return CommitSize(
            files=len(stats), added=sum(a for _, a, _ in stats), deleted=sum(d for _, _, d in stats)
        )

    async def _dispatch_module(
        self,
        run: LiveRun,
        *,
        flow_name: str,
        step_id: str,
        module_name: str,
        mod: ModuleSpec,
        interrupted_rec: ExecutionRecord | None,
        attempt: int,
    ) -> tuple[bool, dict[str, Any], str | None]:
        if not disposable(mod.type, mod.access, self.read_only):
            return await self._run_node(
                run,
                flow_name=flow_name,
                step_id=step_id,
                module_name=module_name,
                mod=mod,
                interrupted_rec=interrupted_rec,
                attempt=attempt,
            )
        nid = f"{flow_name}/{step_id}"
        task, journal = run.task, run.journal
        try:
            if not makes_copies(self.workspace):
                raise RuntimeError(f"workspace provider '{workspace_name(self.workspace)}' makes no disposable checkouts")
            copy: Workspace = self.workspace.checkout_copy(  # type: ignore[union-attr]
                run.ws, f"{journal.run_id}/{task.id}/{module_name}-checkout-{attempt}"
            )
        except (RuntimeError, OSError) as exc:  # GitError is a RuntimeError
            # the node never ran: journal it as started and failed before its process started
            err = f"enforcement.read_only is disposable-checkout: {exc}"
            journal.append(
                NodeStartedEvent(
                    node_id=nid,
                    flow=flow_name,
                    step_id=step_id,
                    module=module_name,
                    node_type=mod.type,
                    task_id=task.id,
                    attempt=attempt,
                    fingerprint=self._module_fingerprint(mod, cwd=run.ws.path),
                    parallel=run.parallel,
                    **self._workspace_state(run.ws),
                    **_enforcement(mod, confining(mod.type, mod.access, self.sandbox), None, None),
                )
            )
            journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="error", error=err))
            return False, {}, err
        try:
            return await self._run_node(
                run.with_workspace(copy),
                flow_name=flow_name,
                step_id=step_id,
                module_name=module_name,
                mod=mod,
                interrupted_rec=interrupted_rec,
                attempt=attempt,
                lane_ws=run.ws,
            )
        finally:
            self.workspace.remove_copy(copy)  # type: ignore[union-attr]

    async def _run_node(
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
    ) -> tuple[bool, dict[str, Any], str | None]:
        """Run the node in `run.ws`; `lane_ws` is the lane when `run.ws` is a disposable copy of it."""
        if mod.type == "exec":
            return await self._run_exec(
                run,
                flow_name=flow_name,
                step_id=step_id,
                module_name=module_name,
                mod=mod,
                attempt=attempt,
                lane_ws=lane_ws,
            )
        return await self._run_agent(
            run,
            flow_name=flow_name,
            step_id=step_id,
            module_name=module_name,
            mod=mod,
            interrupted_rec=interrupted_rec,
            attempt=attempt,
            lane_ws=lane_ws,
        )

    def _watching_silence(
        self, journal: EventJournal, *, nid: str, step_id: str, task_id: str, attempt: int, log_path: Path
    ) -> contextlib.AbstractAsyncContextManager[None]:
        """Journal `step_silent` for each silence of `log_path` while the block runs."""

        def report(last_write: float) -> None:
            journal.append(
                StepSilentEvent(
                    node_id=nid,
                    step_id=step_id,
                    task_id=task_id,
                    attempt=attempt,
                    last_write=epoch_utc(last_write),
                    log_path=str(log_path),
                    after_min=self.silent_step_after_min,
                ),
                catch_listener_errors=True,
            )

        return watching(log_path, after_s=self.silent_step_after_min * 60, clock=self.silence_clock, report=report)

    def _journal_cancelled(self, journal: EventJournal, nid: str, task_id: str, reported: ExecReport) -> None:
        """Journal what the command of a cancelled exec node had reported: its remote runs are paid
        all the same."""
        if reported.cost_usd is None and reported.runs is None:
            return
        event = NodeCancelledEvent(
            node_id=nid,
            task_id=task_id,
            cost_usd=reported.cost_usd,
            runs=reported.runs,
            unlisted_estimated_usd=reported.unlisted_estimated_usd,
        )
        with contextlib.suppress(OSError):  # the cancel goes on when the journal cannot be written
            journal.append(event, catch_listener_errors=True)

    async def _run_exec(
        self,
        run: LiveRun,
        *,
        flow_name: str,
        step_id: str,
        module_name: str,
        mod: ModuleSpec,
        attempt: int,
        lane_ws: Workspace | None = None,
    ) -> tuple[bool, dict[str, Any], str | None]:
        nid = f"{flow_name}/{step_id}"
        task, ws, journal = run.task, run.ws, run.journal
        ctx = self._context(
            task,
            fresh=run.fresh,
            outputs=run.outputs,
            journal=journal,
            ws=ws,
            attempt=(step_id, attempt),
            node=(nid, mod),
            reruns=run.replay.rerun_attempts(node_key(nid, task.id), attempt),
            lane_ws=lane_ws,
        )
        assert mod.cmd is not None
        rendered = cmd = render_template(mod.cmd, ctx, quote=shlex.quote)
        sandbox = confining(mod.type, mod.access, self.sandbox)
        if sandbox is not None:
            cmd = shlex.join(sandbox.wrap(["/bin/sh", "-c", cmd], access=mod.access, cwd=ws.path))
        withheld = withheld_credentials(mod.type, mod.access, self.withheld)
        log_path = journal.run_dir / "logs" / f"{_safe_filename(nid)}-{attempt}.log"
        # one interactive node at a time holds the terminal
        held = self.terminal.lock if mod.interactive else contextlib.nullcontext()
        async with held:
            on_terminal = mod.interactive and self.terminal.attached()
            if mod.interactive and not on_terminal and mod.on_detached == "skip":
                journal.append(
                    NodeSkippedEvent(
                        node_id=nid,
                        flow=flow_name,
                        step_id=step_id,
                        module=module_name,
                        task_id=task.id,
                        reason="interactive module skipped without an attached terminal (on_detached: skip)",
                    )
                )
                return True, {}, None
            return await self._run_exec_command(
                nid=nid,
                flow_name=flow_name,
                step_id=step_id,
                module_name=module_name,
                mod=mod,
                task=task,
                ws=ws,
                journal=journal,
                attempt=attempt,
                lane_ws=lane_ws,
                rendered=rendered,
                cmd=cmd,
                sandbox=sandbox,
                withheld=withheld,
                log_path=log_path,
                on_terminal=on_terminal,
            )

    async def _run_exec_command(
        self,
        *,
        nid: str,
        flow_name: str,
        step_id: str,
        module_name: str,
        mod: ModuleSpec,
        task: Task,
        ws: Workspace,
        journal: EventJournal,
        attempt: int,
        lane_ws: Workspace | None,
        rendered: str,
        cmd: str,
        sandbox: SandboxProvider | None,
        withheld: list[str] | None,
        log_path: Path,
        on_terminal: bool,
    ) -> tuple[bool, dict[str, Any], str | None]:
        heads = self._heads(lane_ws or ws, mod)
        journal.append(
            NodeStartedEvent(
                node_id=nid,
                flow=flow_name,
                step_id=step_id,
                module=module_name,
                node_type="exec",
                task_id=task.id,
                attempt=attempt,
                log_path=str(log_path),
                fingerprint=self._module_fingerprint(mod, cwd=(lane_ws or ws).path),
                head=heads[0],
                dirty=self._dirty(lane_ws or ws),
                **_enforcement(mod, sandbox, withheld, lane_ws),
                stdin=("terminal" if on_terminal else "closed") if mod.interactive else None,
            )
        )
        if mod.interactive and not on_terminal and mod.on_detached == "fail":
            err = "interactive module requires an attached terminal (on_detached: fail)"
            journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="error", error=err))
            return False, {}, err
        t0 = time.monotonic()

        reported = ExecReport()
        setting_up = True
        try:
            with _node_tmp_dir(
                journal.run_dir.name, nid, attempt, exclude=(ws.path, ws.base_dir, journal.run_dir)
            ) as tmp_dir:
                meta_path = tmp_dir / "exec_meta.json"
                exec_env = {
                    **ws.env,
                    "DOP_TASK_ID": task.id,
                    "DOP_TASK_IDS": self._pass_task_ids(journal, task),
                    "DOP_LANE": ws.lane,
                    RUN_ENV: journal.run_id,
                    "TMPDIR": str(tmp_dir),
                    **({"DOP_POLICY": str(self.policy_path.resolve())} if self.policy_path is not None else {}),
                    **_deprecated_env(task.id),
                }
                meta_file = Path(exec_env.setdefault(EXEC_META_FILE_ENV, str(meta_path)))
                own_meta = meta_file == meta_path  # else the workspace names the file
                earlier: list[ExecReport] = []  # what the calls before the current one reported

                def reported_so_far() -> ExecReport:
                    return combine_reports([*earlier, read_exec_report(meta_file)])

                _exec_log_header(log_path, rendered, cmd)
                runner_kwargs: dict[str, Any] = {}
                if withheld is not None:
                    runner_kwargs["withhold_credentials"] = withheld
                if on_terminal:
                    runner_kwargs["interactive"] = True
                    _append_log(log_path, ["# on the terminal: streams not captured"])
                handed = self.terminal.handed_over() if on_terminal else contextlib.nullcontext()

                def watched() -> contextlib.AbstractAsyncContextManager[None]:
                    # a command on the terminal writes nothing to its log, so it is not watched
                    if on_terminal:
                        return contextlib.nullcontext()
                    return self._watching_silence(
                        journal, nid=nid, step_id=step_id, task_id=task.id, attempt=attempt, log_path=log_path
                    )

                setting_up = False
                try:
                    async with handed:
                        async with watched():
                            res = await self.exec_runner(cmd, ws.path, exec_env, **runner_kwargs)
                        retry = mod.retry_on_exit
                        retries = 0
                        while retry is not None and res.returncode in retry.codes and retries < retry.max:
                            retries += 1
                            if own_meta:  # a file per call, so that no retry overwrites an earlier report
                                earlier.append(read_exec_report(meta_file))
                                meta_file = tmp_dir / f"exec_meta-{retries}.json"
                                exec_env = {**exec_env, EXEC_META_FILE_ENV: str(meta_file)}
                            with contextlib.suppress(OSError):  # the retry runs without its log line
                                _append_log(
                                    log_path,
                                    [f"# exit {res.returncode}: retry {retries}/{retry.max} in {retry.wait_seconds:g}s"],
                                )
                            await asyncio.sleep(retry.wait_seconds)  # a wait dopflow chose is no silence
                            async with watched():
                                res = await self.exec_runner(cmd, ws.path, exec_env, **runner_kwargs)
                except OSError:
                    reported = reported_so_far()
                    raise
                except BaseException as exc:
                    # the runner returns the streams only when the command ends, so none reach the log here
                    reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                    with contextlib.suppress(OSError):
                        _append_log(log_path, [f"interrupted: {reason}"])
                    if isinstance(exc, asyncio.CancelledError):
                        self._journal_cancelled(journal, nid, task.id, reported_so_far())
                    raise
                # read while the node's temporary directory, which holds the file, still exists
                reported = reported_so_far()
        except OSError as exc:
            # such as a full disk or a command too large to start: the node ends like any failed command
            with contextlib.suppress(OSError):  # the journal holds the error when the log cannot
                _append_log(log_path, [f"interrupted: {type(exc).__name__}: {exc}"])
            what = "set up" if setting_up else "run"
            err = f"could not {what} the {len(cmd.encode())}-byte command: {exc}"
            journal.append(
                NodeFailedEvent(
                    node_id=nid,
                    task_id=task.id,
                    end_kind="error",
                    error=err,
                    cost_usd=reported.cost_usd,
                    runs=reported.runs,
                    unlisted_estimated_usd=reported.unlisted_estimated_usd,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    cmd=rendered,
                )
            )
            return False, {}, err
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        with contextlib.suppress(OSError):  # the command's result stands without its log
            _exec_log_result(log_path, res)
        node_out, out_err = _outputs_or_error(
            res.stdout, mod.outputs, mod.optional_outputs, mod.output_enums, mod.output_shapes
        )
        if out_err is None:
            node_out, out_err = settle_or_error(node_out, journal.journaled())
        absent = _absent(mod, node_out, out_err)
        moved: MovedHeads = {}
        if res.returncode == 0 and out_err is None:
            moved, out_err = self._moved_heads_or_error(lane_ws or ws, mod, heads)
        if res.returncode == 0 and out_err is not None:
            journal.append(
                NodeFailedEvent(
                    node_id=nid,
                    task_id=task.id,
                    end_kind="error",
                    error=out_err,
                    cost_usd=reported.cost_usd,
                    runs=reported.runs,
                    unlisted_estimated_usd=reported.unlisted_estimated_usd,
                    duration_ms=elapsed_ms,
                    cmd=rendered,
                    exit_code=res.returncode,
                )
            )
            return False, {}, out_err
        if res.returncode == 0:
            journal.append(
                NodeCompletedEvent(
                    node_id=nid,
                    task_id=task.id,
                    cost_usd=reported.cost_usd,
                    runs=reported.runs,
                    unlisted_estimated_usd=reported.unlisted_estimated_usd,
                    duration_ms=elapsed_ms,
                    outputs=node_out,
                    absent=absent,
                    cmd=rendered,
                    exit_code=res.returncode,
                    **moved,
                )
            )
            return True, node_out, None

        err = _exec_error(res)
        retry_spent = mod.retry_on_exit is not None and res.returncode in mod.retry_on_exit.codes
        if retry_spent or (mod.park_on_exit is not None and res.returncode == mod.park_on_exit):
            journal.append(
                NodeWaitingEvent(
                    node_id=nid,
                    task_id=task.id,
                    reason=err,
                    cost_usd=reported.cost_usd,
                    runs=reported.runs,
                    unlisted_estimated_usd=reported.unlisted_estimated_usd,
                    duration_ms=elapsed_ms,
                    cmd=rendered,
                    exit_code=res.returncode,
                )
            )
            raise _RunParked(err)
        journal.append(
            NodeFailedEvent(
                node_id=nid,
                task_id=task.id,
                end_kind="error",
                error=err,
                cost_usd=reported.cost_usd,
                runs=reported.runs,
                unlisted_estimated_usd=reported.unlisted_estimated_usd,
                duration_ms=elapsed_ms,
                outputs=node_out,
                absent=absent,
                cmd=rendered,
                exit_code=res.returncode,
            )
        )
        return False, node_out, err
