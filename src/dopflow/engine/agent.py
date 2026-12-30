"""Agent nodes: route, harness session, the wait on an account limit, the session's outputs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from dopflow.board import SOCKET_ENV, BoardBroker
from dopflow.choices import HarnessSwitchMode
from dopflow.engine.context import parse_requires, render_template
from dopflow.engine.host import EngineHost
from dopflow.engine.node_outputs import _absent, _session_outputs
from dopflow.engine.nodes import MovedHeads, _deprecated_env, _enforcement
from dopflow.engine.routing import NodeStart, _AccountBlocked
from dopflow.engine.run_files import _node_tmp_dir, _output_dir, _safe_filename, _write_prompt
from dopflow.engine.run_state import LiveRun
from dopflow.findings import settle_or_error
from dopflow.journal import (
    ExecutionRecord,
    LockHolder,
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    SessionBoundEvent,
    StickyRoute,
    ToolDeniedEvent,
    node_key,
    session_totals,
    session_usage,
    starts_new_session,
)
from dopflow.outputs import OUTPUT_DIR_ENV, write_declared
from dopflow.protocols import (
    RateWindow,
    RouteRequest,
    RunnerAdapter,
    SandboxProvider,
    SessionRequest,
    SessionResult,
    Workspace,
)
from dopflow.routing import impl_model_of
from dopflow.sandboxes import confining, withheld_credentials
from dopflow.schema import ModuleSpec
from dopflow.slots import RUN_ENV

HarnessFactory = Callable[[str], RunnerAdapter]


def _handover_prompt(
    base_prompt: str,
    *,
    old_harness: str,
    new_harness: str,
    old_log_path: str | None,
    reason: str,
) -> str:
    log_note = (
        f"Previous session log: {old_log_path}\n"
        if old_log_path
        else "No previous session log file was recorded.\n"
    )
    header = (
        f"[dopflow handover: {reason}]\n"
        f"You ({new_harness}) are taking over an interrupted node previously started by {old_harness}.\n"
        "The lane worktree already contains the previous work in progress (WIP) — inspect git status/diff "
        "and continue from the existing work without discarding it.\n"
        f"{log_note}\n"
    )
    return header + base_prompt

log = logging.getLogger(__name__)


class AgentMixin(EngineHost):
    """How a `StepEngine` runs an agent node: route, session, account limits, outputs.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _get_harness(self, name: str) -> RunnerAdapter:
        if name not in self._harnesses:
            self._harnesses[name] = self.harness_factory(name)
        return self._harnesses[name]

    def _node_start(self, ws: Workspace, mod: ModuleSpec, *, label: str) -> NodeStart:
        """The state a writing node's attempt starts on, with a snapshot of it when the workspace
        provider can go back to one (`restore`); empty for a read-only node, which no restart
        resets."""
        if mod.access == "read-only":
            return NodeStart()
        state = None
        if self.workspace is not None and hasattr(self.workspace, "restore"):
            state = self.workspace.snapshot(ws, label)
        return NodeStart(**self._workspace_state(ws), state=state)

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
    ) -> tuple[bool, dict[str, Any], str | None]:
        task, ws, journal = run.task, run.ws, run.journal
        live_sessions, live_routes = run.live_sessions, run.live_routes
        nid = f"{flow_name}/{step_id}"
        nkey = node_key(nid, task.id)
        heads = self._heads(lane_ws or ws, mod)
        reruns = run.replay.rerun_attempts(nkey, attempt)
        ctx = self._context(
            task,
            fresh=run.fresh,
            outputs=run.outputs,
            journal=journal,
            ws=ws,
            attempt=(step_id, attempt),
            node=(nid, mod),
            reruns=reruns,
            lane_ws=lane_ws,
        )
        # a prompt that cannot be read or written fails the node once its start is journaled: see
        # `setting_up`
        prompt_error: OSError | None = None
        try:
            prompt = self._resolve_prompt(mod, ctx, ws.path)
        except OSError as exc:
            prompt, prompt_error = "", exc
        base_prompt = prompt
        prompt_ref = render_template(mod.prompt, ctx) if mod.prompt else None
        resume_ref = render_template(mod.resume_prompt, ctx) if mod.resume_prompt else None
        fingerprint = self._module_fingerprint(
            mod, cwd=(lane_ws or ws).path, prompt_ref=prompt_ref, resume_prompt_ref=resume_ref
        )
        kind, tier = parse_requires(
            mod.requires,
            ctx,
            default_tier=task.tier,
            on_deprecated=lambda: journal.note_deprecated(
                "llm(unit:…)", "llm(task:…)", f"`requires:` of module {module_name}"
            ),
        )
        impl_model = impl_model_of(task.labels)
        route_req = RouteRequest(
            kind=kind,
            tier=tier,
            task_id=task.id,
            after_account=run.after_account(kind, default=impl_model),
        )

        want_resume_session = (run.edge_sessions.pop(nkey, None) or mod.session) == "resume"

        # what a restart of this attempt goes back to: a resumed attempt's is journaled, unless the
        # lane it started on was removed
        start = (
            NodeStart(interrupted_rec.start_head, interrupted_rec.start_dirty, interrupted_rec.start_state)
            if interrupted_rec is not None and not interrupted_rec.start_dropped
            else self._node_start(ws, mod, label=f"{journal.run_id}/{task.id}/{nid}-{attempt}-start")
        )

        def restart(new_route: StickyRoute) -> None:
            nonlocal heads
            self._restart_workspace(
                new_route, start, access=mod.access, nid=nid, task_id=task.id, ws=ws, journal=journal
            )
            # the node's commits count from the restored head, not from one the restart discards
            heads = self._heads(lane_ws or ws, mod)

        prev_route = (
            interrupted_rec.route
            if interrupted_rec is not None and interrupted_rec.route is not None
            else (live_routes.get(nkey) if want_resume_session else None)
        )
        # for an interrupted attempt, the node's session as the replay left it: the one the attempt bound,
        # or the earlier one a continued attempt asked for and no runner reported yet; none for a new one
        prev_session = live_sessions.get(nkey) if interrupted_rec is not None or want_resume_session else None
        prev_log = interrupted_rec.log_path if interrupted_rec is not None else None
        # the work an attempt on a removed lane did, and its log tells of, is gone: nothing to hand over
        hands_over = interrupted_rec is None or not interrupted_rec.start_dropped

        switch_mode: Literal["continue", "park", "takeover", "restart"] | None = None
        takeover_from: str | None = None
        resume_session_id: str | None = None
        route: StickyRoute

        fail_when_blocked = mod.on_blocked == "fail"
        blocked: str | None = None
        try:
            if prev_route is not None and self.harness_override and self.harness_override != prev_route.harness:
                # explicit --harness switch on a resumed node
                mode: HarnessSwitchMode = self.on_harness_switch or "takeover"
                if mode == "park":
                    switch_mode = "park"
                    route = prev_route
                    resume_session_id = prev_session
                    if self.router is not None and route.account:
                        await self._wait_for_sticky_account(
                            route.account,
                            nid=nid,
                            task_id=task.id,
                            journal=journal,
                            blocked_route=route if fail_when_blocked else None,
                        )
                elif mode == "restart":
                    switch_mode = "restart"
                    takeover_from = prev_route.harness
                    route = await self._pick_route(
                        route_req, nid=nid, task_id=task.id, journal=journal, fail_when_blocked=fail_when_blocked
                    )
                    restart(route)
                    resume_session_id = None
                else:
                    switch_mode = "takeover"
                    takeover_from = prev_route.harness
                    route = await self._pick_route(
                        route_req, nid=nid, task_id=task.id, journal=journal, fail_when_blocked=fail_when_blocked
                    )
                    resume_session_id = None
                    if hands_over:
                        prompt = _handover_prompt(
                            prompt,
                            old_harness=prev_route.harness,
                            new_harness=route.harness,
                            old_log_path=prev_log,
                            reason="explicit --harness takeover",
                        )
            elif prev_route is not None:
                # Sticky harness rule (ADR-0001): never switch mid-session
                switch_mode = "continue"
                route = prev_route
                resume_session_id = prev_session
                if self.router is not None and route.account:
                    switched = None
                    if not fail_when_blocked:
                        switched = await self._switch_blocked_sticky(
                            route, route_req, nid=nid, task=task, restart=restart, journal=journal
                        )
                    if switched is None:
                        await self._wait_for_sticky_account(
                            route.account,
                            nid=nid,
                            task_id=task.id,
                            journal=journal,
                            blocked_route=route if fail_when_blocked else None,
                        )
                    else:
                        switch_mode, new_route = switched
                        takeover_from = prev_route.harness
                        resume_session_id = None
                        if switch_mode == "takeover" and hands_over:
                            prompt = _handover_prompt(
                                prompt,
                                old_harness=prev_route.harness,
                                new_harness=new_route.harness,
                                old_log_path=prev_log,
                                reason=f"account limit on {route.account}",
                            )
                        route = new_route
            else:
                if self.router is not None and impl_model and all(prev == kind for prev, _ in run.route_history):
                    problem = self.router.impl_model_problem(route_req)
                    if problem:
                        log.warning("task %s, node %s: label 'impl-model:%s' %s", task.id, nid, impl_model, problem)
                route = await self._pick_route(
                    route_req, nid=nid, task_id=task.id, journal=journal, fail_when_blocked=fail_when_blocked
                )
                resume_session_id = prev_session if want_resume_session else None
        except _AccountBlocked as exc:
            route, blocked = exc.route, str(exc)

        # The follow-up goes only to a session that really continues on its own account: the node runs
        # again with `session: resume`, or `dop resume` continues an attempt that sent it.
        # A takeover, a restart and a fresh start already left `resume_session_id` or `switch_mode` unset.
        prompt_kind: Literal["resume"] | None = None
        continues = switch_mode in ("continue", "park") and resume_session_id is not None
        sent_follow_up = interrupted_rec.prompt_kind == "resume" if interrupted_rec is not None else want_resume_session
        if mod.resume_prompt and continues and sent_follow_up:
            try:
                prompt = self._resolve_prompt(mod, ctx, ws.path, resume=True)
            except OSError as exc:
                prompt_error = exc
            prompt_kind = "resume"

        log_path = journal.run_dir / "logs" / f"{_safe_filename(nid)}-{attempt}.jsonl"
        prompt_rel: str | None = None
        if prompt_error is None:
            try:
                prompt_rel = _write_prompt(journal.run_dir, nid, attempt, prompt)
            except OSError as exc:
                prompt_error = exc

        sandbox = confining(mod.type, mod.access, self.sandbox)
        withheld = withheld_credentials(mod.type, mod.access, self.withheld)

        def journal_started() -> None:
            run.bind_route(nkey, route)
            if starts_new_session(route.harness, switch_mode):
                live_sessions.pop(nkey, None)
            run.record_account(kind, route.account)
            journal.append(
                NodeStartedEvent(
                    node_id=nid,
                    flow=flow_name,
                    step_id=step_id,
                    module=module_name,
                    node_type=mod.type,
                    task_id=task.id,
                    attempt=attempt,
                    account=route.account,
                    harness=route.harness,
                    # a node that fails on a blocked account builds no adapter
                    adapter_contract=(
                        None
                        if blocked is not None
                        else getattr(self._get_harness(route.harness), "contract_version", None)
                    ),
                    model=route.model,
                    effort=route.effort,
                    experiment=route.experiment,
                    arm=route.arm,
                    route=route.route,
                    prefer=route.prefer,
                    log_path=str(log_path),
                    prompt_path=prompt_rel,
                    prompt_kind=prompt_kind,
                    switch_mode=switch_mode,
                    takeover_from=takeover_from,
                    fingerprint=fingerprint,
                    start_state=start.state,
                    parallel=run.parallel,
                    **self._workspace_state(lane_ws or ws),
                    **_enforcement(mod, sandbox, withheld, lane_ws),
                )
            )

        journal_started()
        if blocked is not None:
            journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="limit", error=blocked))
            return False, {}, blocked
        session_env = {
            **ws.env,
            "DOP_TASK_ID": task.id,
            "DOP_TASK_IDS": self._pass_task_ids(journal, task),
            "DOP_LANE": ws.lane,
            RUN_ENV: journal.run_id,
            **_deprecated_env(task.id),
        }
        output_dir = _output_dir(journal.run_dir, nid, task.id, attempt) if mod.outputs else None

        def open_output_dir(*, keep: bool) -> None:
            """The directory the next session delivers into. `keep` is for a session that continues
            the one before it; any other session starts with nothing delivered."""
            if output_dir is None:
                return
            if not keep:
                shutil.rmtree(output_dir, ignore_errors=True)
            write_declared(output_dir, mod.outputs, mod.optional_outputs, mod.output_enums, mod.output_shapes)

        # whether the next session keeps what the one before it delivered
        keep_outputs = interrupted_rec is not None and resume_session_id is not None
        if output_dir is not None:
            session_env[OUTPUT_DIR_ENV] = str(output_dir)

        def watched() -> contextlib.AbstractAsyncContextManager[None]:
            return self._watching_silence(
                journal, nid=nid, step_id=step_id, task_id=task.id, attempt=attempt, log_path=log_path
            )

        def on_event(ev: dict[str, Any]) -> None:
            etype = ev.get("type")
            if etype == "session" and ev.get("session_id"):
                sid = str(ev["session_id"])
                live_sessions[nkey] = sid
                journal.append(SessionBoundEvent(node_id=nid, task_id=task.id, session_id=sid))
            elif etype == "denied":
                journal.append(
                    ToolDeniedEvent(
                        node_id=nid,
                        task_id=task.id,
                        tool=str(ev.get("tool") or "tool"),
                        reason=str(ev.get("reason") or "denied_by_hook"),
                    )
                )
            elif etype == "rate" and self.router is not None and route.account and ev.get("rate"):
                self.router.report_rate(route.account, RateWindow.model_validate(ev["rate"]))

        # A session that ends on an account limit is no failure of the work: the node waits for the
        # reset and continues its own session, at most `policy.limit_retries` times per attempt.
        limit_retries = self.router.spec.policy.limit_retries if self.router is not None else 0
        limit_waits = 0
        with contextlib.ExitStack() as scratch:
            while True:
                t0 = time.monotonic()
                sent = prompt
                harness = self._get_harness(route.harness)
                wrap_argv: Callable[[list[str]], list[str]] | None = None
                if sandbox is not None:

                    def wrap_argv(argv: list[str], _sb: SandboxProvider = sandbox) -> list[str]:
                        return _sb.wrap(argv, access=mod.access, cwd=ws.path)

                # an operating system error while the session is set up ends the node like one of the
                # session itself, and leaves through the `finally` that frees the account
                setting_up = True
                try:
                    if prompt_error is not None:
                        raise prompt_error
                    open_output_dir(keep=keep_outputs)
                    if limit_waits:
                        prompt_rel = _write_prompt(journal.run_dir, nid, attempt, prompt, limit_waits)
                        journal_started()
                    else:
                        tmp_dir = scratch.enter_context(
                            _node_tmp_dir(
                                journal.run_dir.name, nid, attempt, exclude=(ws.path, ws.base_dir, journal.run_dir)
                            )
                        )
                        session_env["TMPDIR"] = str(tmp_dir)
                    setting_up = False
                    if sandbox is not None and not getattr(harness, "applies_sandbox", False):
                        err = (
                            f"sandbox '{sandbox.name}' enforces {mod.access}, but harness "
                            f"'{harness.name}' does not run its sessions through a sandbox"
                        )
                        journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="error", error=err))
                        return False, {}, err
                    if withheld is not None and not getattr(harness, "withholds_credentials", False):
                        err = (
                            f"policy.yaml isolates credentials for {mod.access}, but harness "
                            f"'{harness.name}' does not run its sessions without them"
                        )
                        journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="error", error=err))
                        return False, {}, err
                    account_spec = (
                        self.router.spec.accounts.get(route.account)
                        if self.router is not None and route.account
                        else None
                    )
                    settings_files = [Path(p) for p in account_spec.settings] if account_spec else []
                    hooks = dict(account_spec.hooks) if account_spec else {}
                    if (settings_files or hooks) and not getattr(harness, "merges_settings", False):
                        err = (
                            f"policy.yaml account '{route.account}' names extra settings, but harness "
                            f"'{harness.name}' merges no settings into its sessions"
                        )
                        journal.append(NodeFailedEvent(node_id=nid, task_id=task.id, end_kind="error", error=err))
                        return False, {}, err
                    prior_events = journal.read_events() if resume_session_id else []
                    prior_tokens, prior_cached, prior_cost = (
                        session_totals(prior_events, resume_session_id) if resume_session_id else (0, 0, 0.0)
                    )
                    prior_usage = session_usage(prior_events, resume_session_id) if resume_session_id else None
                    broker = BoardBroker(
                        tasks=self.tasks,
                        journal=journal,
                        node_id=nid,
                        task_id=task.id,
                        default_target_task=None if run.is_wave_run else task.id,
                        attempt=attempt,
                        reruns=reruns,
                        lock=self._board_lock,
                        resume=interrupted_rec is not None or limit_waits > 0,
                        loop=asyncio.get_running_loop(),
                    )
                    with broker as sock_path:
                        attempt_env = {**session_env, SOCKET_ENV: str(sock_path)}
                        req = SessionRequest(
                            prior_tokens=prior_tokens,
                            prior_cached_tokens=prior_cached,
                            prior_cost_usd=prior_cost,
                            prior_usage=prior_usage,
                            cwd=ws.path,
                            prompt=prompt,
                            model=route.model,
                            access=mod.access,
                            effort=route.effort,
                            resume_session_id=resume_session_id,
                            env=attempt_env,
                            withheld_credentials=withheld,
                            name=_safe_filename(f"{step_id}-{attempt}"),
                            kind=mod.type,
                            artifacts_dir=journal.run_dir / "artifacts",
                            log_path=log_path,
                            settings_files=settings_files,
                            hooks=hooks,
                            wrap_argv=wrap_argv,
                        )
                        async with watched():
                            res: SessionResult = await harness.run(req, on_event=on_event)

                        # unknown-session resume failure -> retry once fresh on same sticky harness
                        if not res.ok and res.resume_failed and resume_session_id is not None:
                            broker.reload_prior()
                            # the session is gone, so the fresh one gets the full prompt, never the follow-up
                            prompt, prompt_kind = base_prompt, None
                            switch_mode, takeover_from = None, None
                            fresh_prompt = _handover_prompt(
                                prompt,
                                old_harness=route.harness,
                                new_harness=route.harness,
                                old_log_path=prev_log,
                                reason="previous session id not found",
                            )
                            prompt_rel = _write_prompt(journal.run_dir, nid, attempt, fresh_prompt, limit_waits)
                            journal_started()
                            open_output_dir(keep=False)
                            fresh_req = req.model_copy(
                                update={
                                    "resume_session_id": None,
                                    "prior_tokens": 0,
                                    "prior_cached_tokens": 0,
                                    "prior_cost_usd": 0.0,
                                    "prior_usage": None,
                                    "prompt": fresh_prompt,
                                }
                            )
                            sent = fresh_prompt
                            async with watched():
                                res = await harness.run(fresh_req, on_event=on_event)
                    # flush any board_write listener callbacks queued via call_soon_threadsafe before node completion
                    await asyncio.sleep(0)
                except OSError as exc:
                    # such as a runner that cannot be started: the node ends like any failed session
                    await asyncio.sleep(0)
                    if setting_up:
                        err = f"could not set up the session: {exc}"
                    else:
                        err = (
                            f"harness '{harness.name}' could not run the session on a "
                            f"{len(sent.encode())}-byte prompt: {exc}"
                        )
                    journal.append(
                        NodeFailedEvent(
                            node_id=nid,
                            task_id=task.id,
                            end_kind="error",
                            error=err,
                            duration_ms=int((time.monotonic() - t0) * 1000),
                        )
                    )
                    return False, {}, err
                finally:
                    if self.router is not None and route.account:
                        self.router.release(
                            route.account, holder=LockHolder(run_id=journal.run_id, task_id=task.id, node_id=nid)
                        )

                if res.session_id and live_sessions.get(nkey) != res.session_id:
                    live_sessions[nkey] = res.session_id
                    journal.append(SessionBoundEvent(node_id=nid, task_id=task.id, session_id=res.session_id))
                if res.rate is not None and self.router is not None and route.account:
                    self.router.report_rate(route.account, res.rate)
                if res.end_kind != "limit" or self.router is None or not route.account:
                    break
                resets_at = self.router.limit_reset(route.account, res.rate)
                self.router.report_limit(route.account, resets_at=resets_at)
                if fail_when_blocked or limit_waits >= limit_retries:
                    break
                limit_waits += 1
                prev_log = str(log_path)
                switch_mode, new_route = await self._continue_after_limit(
                    route,
                    route_req,
                    res=res,
                    resets_at=resets_at,
                    retry=limit_waits,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    nid=nid,
                    task=task,
                    restart=restart,
                    journal=journal,
                )
                if switch_mode == "continue":
                    resume_session_id = live_sessions.get(nkey)
                    takeover_from = None
                else:
                    takeover_from = route.harness
                    resume_session_id = None
                    prompt, prompt_kind = base_prompt, None
                    if switch_mode == "takeover":
                        prompt = _handover_prompt(
                            base_prompt,
                            old_harness=route.harness,
                            new_harness=new_route.harness,
                            old_log_path=prev_log,
                            reason=f"account limit on {route.account}",
                        )
                route = new_route
                keep_outputs = resume_session_id is not None
                log_path = journal.run_dir / "logs" / f"{_safe_filename(nid)}-{attempt}.{limit_waits}.jsonl"

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        node_out, out_err, channel = _session_outputs(
            res.text, mod.outputs, output_dir, mod.optional_outputs, mod.output_enums, mod.output_shapes
        )
        if out_err is None:
            node_out, out_err = settle_or_error(node_out, journal.journaled())
        absent = _absent(mod, node_out, out_err)
        cost_usd, cost_usd_estimated = self._cost_pair(route, res)
        moved: MovedHeads = {}
        if res.ok and out_err is None:
            moved, out_err = self._moved_heads_or_error(lane_ws or ws, mod, heads)
        if res.ok and out_err is not None:
            journal.append(
                NodeFailedEvent(
                    node_id=nid,
                    task_id=task.id,
                    end_kind="error",
                    error=out_err,
                    tokens=res.tokens,
                    cached_tokens=res.cached_tokens,
                    cost_usd=cost_usd,
                    cost_usd_estimated=cost_usd_estimated,
                    usage=res.usage,
                    duration_ms=elapsed_ms,
                    denials=res.denials,
                    model=res.model,
                    output_channel=channel,
                )
            )
            return False, {}, out_err
        if res.ok:
            journal.append(
                NodeCompletedEvent(
                    node_id=nid,
                    task_id=task.id,
                    tokens=res.tokens,
                    cached_tokens=res.cached_tokens,
                    cost_usd=cost_usd,
                    cost_usd_estimated=cost_usd_estimated,
                    usage=res.usage,
                    duration_ms=elapsed_ms,
                    denials=res.denials,
                    model=res.model,
                    outputs=node_out,
                    absent=absent,
                    output_channel=channel,
                    **moved,
                )
            )
            return True, node_out, None

        err = res.error or f"{route.harness} exited with {res.end_kind}"
        if res.end_kind == "limit" and limit_retries and limit_waits >= limit_retries:
            err += f" (account limit; policy.limit_retries={limit_retries} exhausted)"
        journal.append(
            NodeFailedEvent(
                node_id=nid,
                task_id=task.id,
                end_kind=res.end_kind,
                error=err,
                tokens=res.tokens,
                cached_tokens=res.cached_tokens,
                cost_usd=cost_usd,
                cost_usd_estimated=cost_usd_estimated,
                usage=res.usage,
                duration_ms=elapsed_ms,
                denials=res.denials,
                model=res.model,
                outputs=node_out,
                absent=absent,
                output_channel=channel,
            )
        )
        return False, node_out, err
