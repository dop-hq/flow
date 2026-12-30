"""The `parallel` step: read-only agent modules that run at the same time (ADR-0013)."""

from __future__ import annotations

import asyncio
from typing import Any, NamedTuple

from dopflow.engine.edges import truncate_tail
from dopflow.engine.errors import _FlowFailure, _raise_if_parked, _RunParked, _TaskParked
from dopflow.engine.host import EngineHost
from dopflow.engine.run_state import LiveRun
from dopflow.journal import (
    FailedMember,
    JournalEvent,
    NodeFailedEvent,
    NodeWaitingEvent,
    ParallelEndedEvent,
    build_replay_log,
    latest_pass,
    node_key,
)
from dopflow.schema import StepSpec


class _MemberEnd(NamedTuple):
    """How a member's latest attempt ended, and the account it ran on when it ran on one."""

    ok: bool
    outputs: dict[str, Any]
    ran: list[tuple[str, str | None]]


class _Reset(NamedTuple):
    """When the account of a failed member is free again; `until` is `wait_seconds` from now."""

    account: str
    wait_seconds: int
    until: int


def _step_ends(events: list[JournalEvent], nid: str, task_id: str) -> list[ParallelEndedEvent]:
    """The ends of the parallel step `nid` for a task in the latest pass, in journal order."""
    return [
        ev
        for ev in latest_pass(events)
        if isinstance(ev, ParallelEndedEvent) and (ev.node_id, ev.task_id) == (nid, task_id)
    ]


def _resets_waited_out(ends: list[ParallelEndedEvent], now: int) -> int:
    """How many resets this pass of a step has waited out by `now`: its latest ends that wait, less
    those a resume came back to before their reset."""
    waits: list[ParallelEndedEvent] = []
    for ev in reversed(ends):
        if ev.outcome != "waits":
            break
        waits.insert(0, ev)
    # when each wait was followed by the next end: `wait_seconds` before that end's own reset
    followed = [*((ev.until or 0) - (ev.wait_seconds or 0) for ev in waits[1:]), now]
    return sum(later >= (ev.until or 0) for ev, later in zip(waits, followed, strict=False))


class ParallelMixin(EngineHost):
    """How a `StepEngine` runs a `parallel` step.

    Each member runs as the node `<flow>/<module>` on a view of the run as the step found it, so no
    member sees what another delivers, whichever ends first. The step takes over their outputs and
    accounts in the order of `modules` once all have ended, and journals `parallel_ended`.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    async def _run_parallel(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> None:
        assert step.modules is not None and step.into is not None
        nid = f"{flow_name}/{step.step_id}"
        ends: dict[str, _MemberEnd] = {}
        while True:
            await self._run_members(run, flow_name, step, [m for m in step.modules if m not in ends], ends)
            failed = self._failed_members(run, flow_name, step.modules, ends)
            outcome = self._end_parallel(run, flow_name=flow_name, step=step, failed=failed)
            if outcome.outcome != "waits":
                break
            await self._wait_for_reset(run, nid, outcome)
            # the wait goes on as a resume does: the journal says which attempts run again
            run.replay = build_replay_log(run.journal.journaled())
            for member in failed:
                del ends[member.module]

        for module in step.modules:
            end = ends[module]
            for key in self.workflow.modules[module].outputs:
                if key in end.outputs:
                    run.outputs[key] = end.outputs[key]
                else:  # an earlier round's value is not this round's
                    run.outputs.pop(key, None)
            run.route_history.extend(end.ran)
        run.outputs[step.into] = [member.model_dump() for member in failed]
        for module in step.modules:
            _raise_if_parked(ends[module].outputs, f"{flow_name}/{module}")
        if outcome.outcome == "failed":
            named = "; ".join(f"{m.module}: {truncate_tail(m.error or 'failed', 500)}" for m in failed)
            raise _FlowFailure(
                f"parallel step {nid}: {len(ends) - len(failed)} of {len(ends)} members delivered, "
                f"min is {step.min_delivered} ({named})"
            )

    async def _run_members(
        self, run: LiveRun, flow_name: str, step: StepSpec, modules: list[str], ends: dict[str, _MemberEnd]
    ) -> None:
        """Run `modules` at the same time and add how each ended to `ends`. What stops the run, such
        as a park on an account, is raised once every member has ended or stopped."""
        before = len(run.route_history)

        async def member(module: str) -> None:
            view = run.member_view(step.step_id)
            ok, outputs, _ = await self._execute_module(
                view,
                flow_name=flow_name,
                step_id=module,
                module_name=module,
                mod=self.workflow.modules[module],
            )
            ends[module] = _MemberEnd(ok, outputs, view.route_history[before:][-1:])

        results = await asyncio.gather(*(member(m) for m in modules), return_exceptions=True)
        stops = [r for r in results if isinstance(r, BaseException)]
        if not stops:
            return
        parks = [s for s in stops if isinstance(s, _RunParked)]
        if len(parks) < len(stops):
            others = [s for s in stops if not isinstance(s, _RunParked)]
            # an error of dopflow's own comes before a flow that failed
            raise next((s for s in others if not isinstance(s, _FlowFailure | _TaskParked)), others[0])
        # a park on an account ends by itself, and the first to end lets the run go on
        raise min(parks, key=lambda p: (p.account is not None, p.until or 0))

    def _failed_members(
        self, run: LiveRun, flow_name: str, modules: list[str], ends: dict[str, _MemberEnd]
    ) -> list[FailedMember]:
        """The members whose latest attempt failed, in the order of `modules`."""
        errors = {
            ev.node_id: ev
            for ev in run.journal.journaled()
            if isinstance(ev, NodeFailedEvent) and ev.task_id == run.task.id
        }
        failed = []
        for module in modules:
            if ends[module].ok:
                continue
            node = f"{flow_name}/{module}"
            ev = errors[node]
            failed.append(
                FailedMember(
                    module=module, node=node, end_kind=ev.end_kind, error=truncate_tail(ev.error) if ev.error else None
                )
            )
        return failed

    def _end_parallel(
        self, run: LiveRun, *, flow_name: str, step: StepSpec, failed: list[FailedMember]
    ) -> ParallelEndedEvent:
        """Decide how the step ended and journal it; a resume that comes to an end the journal holds
        takes that one."""
        assert step.modules is not None and step.into is not None
        nid, task_id = f"{flow_name}/{step.step_id}", run.task.id
        attempts = {m: run.cursors[node_key(f"{flow_name}/{m}", task_id)] for m in step.modules}
        ends = _step_ends(run.journal.journaled(), nid, task_id)
        for ev in reversed(ends):
            if ev.attempts == attempts:
                return ev
        ended = ParallelEndedEvent(
            node_id=nid,
            task_id=task_id,
            flow=flow_name,
            step_id=step.step_id,
            attempts=attempts,
            failed=failed,
            min=step.min_delivered,
            into=step.into,
            outcome="ok",
        )
        if len(attempts) - len(failed) < step.min_delivered:
            reset = self._first_reset(run, failed)
            if (
                reset is None
                or self.router is None
                or _resets_waited_out(ends, int(self.router.now())) >= self.router.spec.policy.limit_retries
            ):
                ended.outcome = "failed"
            else:
                ended.outcome = "waits"
                ended.account, ended.wait_seconds, ended.until = reset
        run.journal.append(ended)
        return ended

    def _first_reset(self, run: LiveRun, failed: list[FailedMember]) -> _Reset | None:
        """The first reset among the accounts whose quota failed a member; None when no quota did."""
        resets = []
        for member in failed:
            route = run.live_routes.get(node_key(member.node, run.task.id))
            if member.end_kind != "limit" or self.router is None or route is None or not route.account:
                continue
            if not self.router.has_account(route.account):
                continue
            blocked, wait_s, _ = self.router.block_of(route.account)
            wait = (wait_s or 0) if blocked else 0
            resets.append(_Reset(route.account, wait, int(self.router.now()) + wait))
        return min(resets, key=lambda r: r.wait_seconds, default=None)

    async def _wait_for_reset(self, run: LiveRun, nid: str, ended: ParallelEndedEvent) -> None:
        """Wait until the account `ended` names is free; a wait beyond
        `policy.wait_for_reset_up_to_min` parks the run."""
        assert self.router is not None and ended.account is not None and ended.until is not None
        wait = max(0, ended.until - int(self.router.now()))
        limit = self.router.spec.policy.wait_for_reset_up_to_min * 60
        too_few = f"{len(ended.attempts) - len(ended.failed)} of {len(ended.attempts)} members delivered, min is {ended.min}"
        reason = f"parked on {ended.account}: {too_few}; the failed members run again after the reset"
        run.journal.append(
            NodeWaitingEvent(
                node_id=nid, task_id=run.task.id, reason=reason, wait_seconds=wait, resets_at=ended.until
            )
        )
        if wait > limit:
            raise _RunParked(
                f"parallel step {nid} parked: {too_few}, and account '{ended.account}' is blocked for {wait}s "
                f"(> wait_for_reset_up_to_min={limit}s); dop resume continues it",
                account=ended.account,
                until=ended.until,
            )
        await self.sleep_fn(float(wait))
        # a clock that did not advance would wait for the same reset forever
        blocked, still, why = self.router.block_of(ended.account)
        if blocked and wait and still == wait:
            raise _FlowFailure(f"account '{ended.account}' remained blocked after waiting: {why}")
