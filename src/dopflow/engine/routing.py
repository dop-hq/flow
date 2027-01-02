"""Account routing of agent nodes: picking a route, waiting for a sticky account, parking on
quota."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal, NamedTuple

from dopflow.choices import HarnessSwitchMode
from dopflow.engine.errors import _FlowFailure, _RunParked
from dopflow.engine.host import EngineHost
from dopflow.journal import (
    EventJournal,
    LockAcquiredEvent,
    LockHolder,
    LockWaitingEvent,
    NodeWaitingEvent,
    RouteFallbackEvent,
    StickyRoute,
)
from dopflow.live_usage import split_session_cost
from dopflow.protocols import RouteDecision, RouteRequest, SessionResult, Task, Workspace
from dopflow.routing import RESET_MARGIN_SECONDS, UNKNOWN_HARNESS_MODEL, BusyDecision

log = logging.getLogger(__name__)


SleepFn = Callable[[float], Awaitable[None]]


class NodeStart(NamedTuple):
    """The workspace as a node's attempt started on it: its HEAD, whether it held uncommitted
    changes, and the snapshot of both for a writing agent node."""

    head: str | None = None
    dirty: bool | None = None
    state: str | None = None


class _AccountBlocked(Exception):
    """No account of a node with `on_blocked: fail` is free of a quota block. `route` is the one the
    node would have run on, on the account that frees up first; no slot of it is held."""

    def __init__(self, route: StickyRoute, reason: str) -> None:
        super().__init__(reason)
        self.route = route


def _slot_holder(journal: EventJournal, task_id: str, nid: str) -> LockHolder:
    """Who a slot of an account is held by."""
    return LockHolder(run_id=journal.run_id, task_id=task_id, node_id=nid)


class _SlotWait:
    """Journals a node's wait for a slot of an account as a wait for a lock: the runs that hold the
    slots, again each time they change, and the end of the wait."""

    def __init__(self, journal: EventJournal, nid: str, task_id: str) -> None:
        self._journal, self._nid, self._task_id = journal, nid, task_id
        self._told: tuple[str, list[LockHolder]] | None = None

    def tell(self, accounts: Sequence[str], holders: list[LockHolder] | None) -> None:
        """`holders` hold the slots of `accounts`; None when no slot of the machine is held."""
        if holders is None:
            return
        state = (", ".join(accounts), holders)
        if state != self._told:
            self._journal.append(
                LockWaitingEvent(
                    node_id=self._nid, task_id=self._task_id, kind="account", lock=state[0], holders=holders
                )
            )
            self._told = state

    def done(self, account: str) -> None:
        """The node holds a slot of `account`."""
        if self._told is not None:
            self._journal.append(
                LockAcquiredEvent(node_id=self._nid, task_id=self._task_id, kind="account", lock=account)
            )
            self._told = None

    def drop(self) -> None:
        """The node waits for something else now."""
        self._told = None


class RoutingMixin(EngineHost):
    """How a `StepEngine` picks an account and waits for one: routes, quota waits, parking.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _cost_pair(self, route: StickyRoute, res: SessionResult) -> tuple[float | None, float | None]:
        """Split a session's dollar cost into `(cost_usd, cost_usd_estimated)` according to the
        routed account's `billing` mode (`api` vs `subscription`) and `prices`."""
        account = self.router.spec.accounts.get(route.account) if (self.router is not None and route.account) else None
        return split_session_cost(
            account=account,
            runner_cost_usd=res.cost_usd,
            usage=res.usage,
            models=(res.model, route.model),
        )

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
    ) -> tuple[Literal["continue", "takeover", "restart"], StickyRoute]:
        """After a session ended on an account limit: journal the wait, then wait for the account's
        reset and keep the route (`continue`). A reset beyond `policy.wait_for_reset_up_to_min`
        applies the harness-switch mode: `park` ends the run interrupted, `takeover` and `restart`
        return a new route (`restart` calls `restart` with it first)."""
        assert self.router is not None and route.account
        policy = self.router.spec.policy
        max_wait_s = policy.wait_for_reset_up_to_min * 60
        blocked, wait_s, _ = self.router.block_of(route.account)
        w = (wait_s or 0) if blocked else 0
        blocked_until = int(self.router.now()) + w
        # the account can stay blocked beyond the reset the session reported
        reset = resets_at if resets_at is not None and blocked_until <= resets_at + RESET_MARGIN_SECONDS else blocked_until
        too_long = w > max_wait_s
        mode: HarnessSwitchMode = self.on_harness_switch or "takeover"
        counted = f"limit retry {retry}/{policy.limit_retries}"
        reason = (
            f"account limit on {route.account}: reset beyond wait_for_reset_up_to_min "
            f"({policy.wait_for_reset_up_to_min} min), {mode} ({counted})"
            if too_long
            else f"account limit on {route.account}: waiting for the reset to continue the session ({counted})"
        )
        cost_usd, cost_usd_estimated = self._cost_pair(route, res)
        journal.append(
            NodeWaitingEvent(
                node_id=nid,
                task_id=task.id,
                reason=reason,
                wait_seconds=w,
                resets_at=reset,
                tokens=res.tokens,
                cached_tokens=res.cached_tokens,
                cost_usd=cost_usd,
                cost_usd_estimated=cost_usd_estimated,
                usage=res.usage,
                duration_ms=duration_ms,
            )
        )
        if not too_long:
            await self._wait_for_sticky_account(route.account, nid=nid, task_id=task.id, journal=journal, announced=True)
            return "continue", route
        if mode == "park":
            raise _RunParked(
                f"node {nid} parked on {route.account}: account limit, reset in {w}s is beyond "
                f"wait_for_reset_up_to_min; dop resume continues it",
                account=route.account,
                until=reset,
            )
        try:
            new_route = await self._pick_route(route_req, nid=nid, task_id=task.id, journal=journal)
        except (_FlowFailure, _RunParked) as exc:
            # no other account comes free within the wait either: a quota limit is no failure
            raise _RunParked(
                f"node {nid} parked on {route.account}: account limit, reset in {w}s is beyond "
                f"wait_for_reset_up_to_min and no account is free for {mode} ({exc}); dop resume continues it",
                account=route.account,
                until=reset,
            ) from exc
        # reset only once a route is found, so a parked node keeps its work in progress
        if mode == "restart":
            restart(new_route)
        return mode, new_route

    async def _switch_blocked_sticky(
        self,
        route: StickyRoute,
        route_req: RouteRequest,
        *,
        nid: str,
        task: Task,
        restart: Callable[[StickyRoute], None],
        journal: EventJournal,
    ) -> tuple[Literal["takeover", "restart"], StickyRoute] | None:
        """A resumed node whose sticky account is blocked beyond `policy.wait_for_reset_up_to_min`
        applies the harness-switch mode, as a session that ended on the limit does. `takeover` and
        `restart` return a new route (`restart` calls `restart` with it first). `None`: the account is
        not blocked that long, or the mode is `park`; the caller then waits for the account, which parks
        the run when the wait is too long. With no account free within the wait, the run parks."""
        if self.router is None or not route.account or not self.router.has_account(route.account):
            return None
        blocked, wait_s, reason = self.router.block_of(route.account)
        w = (wait_s or 0) if blocked else 0
        if w <= self.router.spec.policy.wait_for_reset_up_to_min * 60:
            return None
        mode: HarnessSwitchMode = self.on_harness_switch or "takeover"
        if mode == "park":
            return None
        journal.append(
            NodeWaitingEvent(
                node_id=nid,
                task_id=task.id,
                reason=(
                    f"account {route.account} blocked beyond wait_for_reset_up_to_min "
                    f"({self.router.spec.policy.wait_for_reset_up_to_min} min): {reason or 'quota blocked'}, {mode}"
                ),
                wait_seconds=w,
                resets_at=int(self.router.now()) + w,
            )
        )
        try:
            new_route = await self._pick_route(route_req, nid=nid, task_id=task.id, journal=journal)
        except (_FlowFailure, _RunParked) as exc:
            # no other account comes free within the wait either: a quota block is no failure
            raise _RunParked(
                f"node {nid} parked on {route.account}: account blocked for {w}s is beyond "
                f"wait_for_reset_up_to_min and no account is free for {mode} ({exc}); dop resume continues it",
                account=route.account,
                until=int(self.router.now()) + w,
            ) from exc
        # reset only once a route is found, so a parked node keeps its work in progress
        if mode == "restart":
            restart(new_route)
        return mode, new_route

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
    ) -> None:
        """Before a node restarts on `route`, bring the workspace it writes back to `start`, keeping
        what it holds beyond that first; earlier commits of the lane stay. A read-only node's
        workspace stays as it is. A workspace that cannot go back parks the run, releasing the slot
        `route` reserved."""
        if access == "read-only" or self.workspace is None:
            return
        label = f"{journal.run_id}-{ws.lane}-{task_id}"
        restore = getattr(self.workspace, "restore", None)
        try:
            if restore is not None and start.state is not None:
                restore(ws, start.state, label)
            elif self.workspace.head(ws) is None:
                return  # a provider without commits resets nothing
            elif start.head is not None and start.dirty is False:
                self.workspace.reset(ws, start.head, label)
            else:
                raise RuntimeError("neither the journal nor the workspace provider holds the state the node started on")
        except Exception as exc:
            if self.router is not None and route.account:
                self.router.release(route.account, holder=_slot_holder(journal, task_id, nid))
            reason = (
                f"node {nid} parked: cannot restart it from the state it started on: {exc}; "
                "dop resume --on-harness-switch takeover continues it"
            )
            journal.append(NodeWaitingEvent(node_id=nid, task_id=task_id, reason=reason))
            raise _RunParked(reason) from exc

    async def _wait_for_sticky_account(
        self,
        account_name: str,
        *,
        nid: str,
        task_id: str,
        journal: EventJournal,
        announced: bool = False,
        blocked_route: StickyRoute | None = None,
    ) -> None:
        """Wait until the sticky account is neither quota-blocked nor full, then hold one of its slots.

        An account absent from the policy stops the run at once. A quota block beyond
        `policy.wait_for_reset_up_to_min` parks the run (it ends interrupted).
        `announced`: the caller has already journaled the first quota wait. With `blocked_route` a
        quota block raises `_AccountBlocked` with it instead of waiting."""
        assert self.router is not None
        if not self.router.has_account(account_name):
            raise _FlowFailure(
                f"node {nid} cannot continue: account '{account_name}' is not in the policy; "
                "restore the account in the policy, or resume with --harness <another harness> to hand the node over"
            )
        max_wait_s = self.router.spec.policy.wait_for_reset_up_to_min * 60
        announced_busy = False
        holder = _slot_holder(journal, task_id, nid)
        slot_wait = _SlotWait(journal, nid, task_id)
        probe = True  # false after a wait for a slot that read the windows off the event loop
        while True:
            blocked, wait_s, reason = self.router.block_of(account_name, probe=probe)
            if not blocked:
                if self.router.try_reserve(account_name, holder=holder):
                    slot_wait.done(account_name)
                    return
                if not announced_busy:
                    announced_busy = True
                    journal.append(
                        NodeWaitingEvent(
                            node_id=nid,
                            task_id=task_id,
                            reason=f"parked on {account_name}: max_concurrent reached",
                        )
                    )
                slot_wait.tell([account_name], self.router.slot_holders([account_name]))
                probe = await self.router.wait_for_release()
                continue
            slot_wait.drop()
            if blocked_route is not None:
                raise _AccountBlocked(blocked_route, f"account {account_name} blocked: {reason or 'quota'}")
            announced_busy = False  # a slot wait after this quota wait is journaled anew
            w = wait_s or 0
            if not announced:
                journal.append(
                    NodeWaitingEvent(
                        node_id=nid,
                        task_id=task_id,
                        reason=f"parked on {account_name}: {reason or 'quota blocked'}",
                        wait_seconds=w,
                        resets_at=int(self.router.now()) + w,
                    )
                )
            announced = False
            if w > max_wait_s:
                raise _RunParked(
                    f"node {nid} parked: account '{account_name}' blocked for {w}s "
                    f"(> wait_for_reset_up_to_min={max_wait_s}s): {reason}; dop resume continues it",
                    account=account_name,
                    until=int(self.router.now()) + w,
                )
            await self.sleep_fn(max(0.0, float(w)))
            # If clock did not advance (e.g. static test clock), avoid infinite loop
            still_blocked, new_w, _ = self.router.block_of(account_name)
            if still_blocked and new_w == wait_s:
                raise _FlowFailure(f"account '{account_name}' remained blocked after waiting: {reason}")
            probe = True

    async def _pick_route(
        self,
        req: RouteRequest,
        *,
        nid: str,
        task_id: str,
        journal: EventJournal,
        fail_when_blocked: bool = False,
    ) -> StickyRoute:
        """Pick and reserve an account for the node, waiting for a slot or a quota reset. With
        `fail_when_blocked` a quota block raises `_AccountBlocked` instead of waiting."""
        if self.router is None:
            harness = self.default_harness()
            model = getattr(self._get_harness(harness), "default_model", None) or UNKNOWN_HARNESS_MODEL
            return StickyRoute(account=None, harness=harness, model=model)

        max_wait_s = self.router.spec.policy.wait_for_reset_up_to_min * 60
        announced_busy = False
        holder = _slot_holder(journal, task_id, nid)
        slot_wait = _SlotWait(journal, nid, task_id)
        probe = True  # false after a wait for a slot that read the windows off the event loop
        while True:
            # picks and reserves in one synchronous step: no other lane runs in between
            dec: RouteDecision = self.router.pick_with_override(
                req, self.harness_override, holder=holder, probe=probe
            )
            if dec.harness and dec.model and not dec.busy and dec.wait_seconds is None:
                if dec.fallback:
                    reason = dec.reason or "primary accounts unavailable"
                    log.warning(
                        "route '%s' fell back to '%s' for %s: %s",
                        dec.route or "",
                        dec.account or "",
                        nid,
                        reason,
                    )
                    journal.append(
                        RouteFallbackEvent(
                            node_id=nid,
                            task_id=task_id,
                            route=dec.route or "",
                            account=dec.account or "",
                            reason=reason,
                        )
                    )
                slot_wait.done(dec.account or "")
                return StickyRoute(
                    account=dec.account,
                    harness=dec.harness,
                    model=dec.model,
                    effort=dec.effort,
                    experiment=dec.experiment,
                    arm=dec.arm,
                    route=dec.route,
                    prefer=dec.prefer,
                )
            if dec.refused:
                raise _FlowFailure(f"node {nid} cannot be routed: {dec.reason}")
            if dec.busy:
                # the accounts the route waits for are at max_concurrent: queue until a lane releases a slot
                if not announced_busy:
                    announced_busy = True
                    journal.append(
                        NodeWaitingEvent(node_id=nid, task_id=task_id, reason=dec.reason or "accounts busy")
                    )
                if isinstance(dec, BusyDecision):
                    slot_wait.tell(dec.full, self.router.slot_holders(dec.full))
                probe = await self.router.wait_for_release()
                continue
            announced_busy = False
            slot_wait.drop()
            if fail_when_blocked and dec.wait_account is not None:
                account = dec.wait_account
                harness = self.router.spec.accounts[account].harness
                model, effort = self.router.session_model(
                    harness, self.router.model_for(account, req), req, self.router.effort_for(account, req)
                )
                raise _AccountBlocked(
                    StickyRoute(account=account, harness=harness, model=model, effort=effort),
                    f"no account available: {dec.reason or 'quota'}",
                )
            wait_s = dec.wait_seconds if dec.wait_seconds is not None else 5
            too_long = wait_s > max_wait_s
            # a wait for an account's reset parks the run beyond the limit: a quota wait is no node
            # failure (P3); a wait no account bounds (none eligible) fails the node
            park = too_long and dec.wait_account is not None
            until = int(self.router.now()) + wait_s
            reason = dec.reason or "waiting for account"
            if park:
                reason = (
                    f"parked on {dec.wait_account}: {reason}; wait {wait_s}s > limit {max_wait_s}s, "
                    "dop resume continues it"
                )
            journal.append(
                NodeWaitingEvent(
                    node_id=nid,
                    task_id=task_id,
                    reason=reason,
                    wait_seconds=wait_s,
                    resets_at=until if park else None,
                )
            )
            if too_long and not park:
                raise _FlowFailure(
                    f"no account available ({dec.reason}; wait {wait_s}s > limit {max_wait_s}s)"
                )
            if park:
                raise _RunParked(
                    f"node {nid} parked: no account available ({dec.reason}; wait {wait_s}s > limit "
                    f"{max_wait_s}s); dop resume continues it",
                    account=dec.wait_account,
                    until=until,
                )
            await self.sleep_fn(max(0.0, float(wait_s)))
            again = self.router.preview(req, harness_override=self.harness_override)
            if again.wait_seconds is not None and again.wait_seconds == dec.wait_seconds:
                raise _FlowFailure(f"no account became available after waiting: {dec.reason}")
            probe = True
