"""Subscription-aware routing policy and deterministic SHA-256 experiment router."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import cast

from pydantic import BaseModel

from dopflow import slots
from dopflow.choices import OnBusy, Prefer
from dopflow.harnesses import adapter_for, available_harnesses
from dopflow.journal import LockHolder
from dopflow.protocols import RateWindow, RouteDecision, RouteRequest, RunnerAdapter
from dopflow.schema import (
    ALL_ROUTES,
    AccountSpec,
    ExperimentArmSpec,
    ModelEntry,
    NoRoute,
    PolicySpec,
    RouteOverride,
    RouteOverrideEntry,
)

log = logging.getLogger(__name__)

RESET_MARGIN_SECONDS = 120
FALLBACK_COOLDOWN_SECONDS = 900
# the model of a harness whose adapter is not installed or declares none
UNKNOWN_HARNESS_MODEL = "default"
IMPL_MODEL_PREFIX = "impl-model:"
"""Task label prefix declaring the implementer account or model (e.g. `impl-model:agy-gemini`)."""


def impl_model_of(labels: Iterable[str]) -> str | None:
    """The value of the first `impl-model:<value>` label in `labels`, or None."""
    for label in labels:
        if label.startswith(IMPL_MODEL_PREFIX):
            value = label[len(IMPL_MODEL_PREFIX) :].strip()
            if value:
                return value
    return None


def assign_experiment_arm(task_id: str, arms: dict[str, ExperimentArmSpec]) -> str:
    """Deterministically assign an experiment arm via `sha256(task_id)` and arm weights."""
    if not arms:
        raise ValueError("arms must not be empty")
    total_weight = sum(arm.weight for arm in arms.values())
    if total_weight <= 0:
        raise ValueError("total arm weight must be positive")
    digest = hashlib.sha256(task_id.encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], "big") % total_weight
    cursor = 0
    last_name = ""
    for arm_name, arm_spec in arms.items():
        last_name = arm_name
        cursor += arm_spec.weight
        if bucket < cursor:
            return arm_name
    return last_name


@dataclass(frozen=True)
class EffectiveRoute:
    """A route as a run takes it (`PolicyRouter.effective_routes`): `accounts_from` is `route`,
    `--route` or `all accounts` (a request no route matches); `prefer_from` is `--route`,
    `--prefer`, `route` or `policy.prefer`; `on_busy_from` is `--on-busy`, `route` or `policy.on_busy`."""

    key: str
    accounts: list[str]
    prefer: Prefer
    accounts_from: str
    prefer_from: str
    on_busy: OnBusy
    on_busy_from: str
    fallback: list[str] = field(default_factory=list)


@dataclass
class _AccountRuntimeState:
    active: int = 0
    rate: RateWindow | None = None
    live: RateWindow | None = None  # what the last live read gave
    cooldown_until: float = 0.0
    cooldown_reason: str | None = None
    usage_warning: str | None = None  # the failed live read this account last warned about


@dataclass(frozen=True)
class _BlockInfo:
    blocked: bool
    until: float = 0.0
    reason: str | None = None


class BusyDecision(RouteDecision):
    """A decision to wait for a free slot; `full` names the accounts at their `max_concurrent`."""

    full: tuple[str, ...] = ()


class AccountStatus(BaseModel):
    """Read-only snapshot of one configured account for `dop plan`."""

    name: str
    harness: str
    quota_bucket: str | None = None
    active: int = 0
    max_concurrent: int | None = None
    shared: bool = False
    """Whether `active` and `max_concurrent` cover every dop process of the machine."""
    five_hour_util: float | None = None
    five_hour_resets_at: int | None = None
    seven_day_util: float | None = None
    seven_day_resets_at: int | None = None
    stop_five_hour: float
    stop_seven_day: float
    blocked: bool = False
    reason: str | None = None
    wait_seconds: int | None = None
    resets_at: int | None = None
    usage_note: str | None = None


def headroom_of(rate: RateWindow | None, account: AccountSpec, now_s: float) -> float | None:
    """The account's quota headroom: the smallest `stop_at` threshold at `now_s` minus the utilization, over
    the windows with a known utilization. A window whose reset has passed counts as unused. None
    when no window's utilization is known."""
    if rate is None:
        return None
    stop_five_hour, stop_seven_day = account.stop_at.at(now_s)
    rooms = [
        threshold - (0.0 if resets_at is not None and resets_at <= now_s else util)
        for util, resets_at, threshold in (
            (rate.five_hour_util, rate.five_hour_resets_at, stop_five_hour),
            (rate.seven_day_util, rate.seven_day_resets_at, stop_seven_day),
        )
        if util is not None
    ]
    return min(rooms) if rooms else None


def evaluate_rate_block(
    rate: RateWindow | None,
    account: AccountSpec,
    now_s: float,
    *,
    margin_s: int = RESET_MARGIN_SECONDS,
) -> _BlockInfo:
    """Check an account's `RateWindow` against the `account.stop_at` thresholds at `now_s`."""
    if rate is None:
        return _BlockInfo(blocked=False)

    latest_until = 0.0
    why: str | None = None

    stop_five_hour, stop_seven_day = account.stop_at.at(now_s)
    windows = (
        ("5h", rate.five_hour_util, rate.five_hour_resets_at, stop_five_hour),
        ("7d", rate.seven_day_util, rate.seven_day_resets_at, stop_seven_day),
    )
    for label, util, resets_at, threshold in windows:
        if resets_at is not None and resets_at <= now_s:
            continue
        over = util is not None and util >= threshold
        if not over:
            continue
        until = float(resets_at + margin_s) if resets_at is not None else now_s + FALLBACK_COOLDOWN_SECONDS
        if until >= latest_until:
            latest_until = until
            pct_u = round((util or 0.0) * 100)
            pct_t = round(threshold * 100)
            why = f"{label} quota {pct_u}% (>= {pct_t}%)"

    if latest_until > now_s:
        return _BlockInfo(blocked=True, until=latest_until, reason=why)

    if rate.status == "rejected":
        resets_candidates = [
            r
            for r in (rate.five_hour_resets_at, rate.seven_day_resets_at)
            if r is not None and r > now_s
        ]
        if resets_candidates:
            until = float(max(resets_candidates) + margin_s)
            return _BlockInfo(blocked=True, until=until, reason="quota rejected")
        # If all reset timestamps are in the past, only block if no reset timestamp was known
        if rate.five_hour_resets_at is None and rate.seven_day_resets_at is None:
            return _BlockInfo(
                blocked=True,
                until=now_s + FALLBACK_COOLDOWN_SECONDS,
                reason="quota rejected",
            )

    return _BlockInfo(blocked=False)


def _with_stop_at(spec: PolicySpec, override: RouteOverride | None) -> PolicySpec:
    """`spec` with the `stop_at` thresholds `--stop-at` sets for this run; `spec` itself without any."""
    if override is None or not override.stop_at:
        return spec
    accounts = dict(spec.accounts)
    for name, account in spec.accounts.items():
        limit = override.stop_at_of(name)
        if limit is not None:
            accounts[name] = account.model_copy(update={"stop_at": limit.apply(account.stop_at)})
    return spec.model_copy(update={"accounts": accounts})


_BUILT_AT_START = ("enforcement", "notifiers", "paths")
"""Policy sections a run builds its providers from when it starts."""


def policy_changes(old: PolicySpec, new: PolicySpec) -> list[str]:
    """One line per value that differs between the two policies: `<key>: <old> -> <new>`."""

    def flat(value: object, key: str) -> Iterator[tuple[str, object]]:
        if isinstance(value, dict) and value:
            for name, item in value.items():
                yield from flat(item, f"{key}.{name}" if key else str(name))
        else:
            yield key, value

    before, after = (dict(flat(p.model_dump(mode="json", exclude={"source"}), "")) for p in (old, new))
    lines = []
    for key in sorted(before.keys() | after.keys()):
        if before.get(key) == after.get(key):
            continue
        shown = [json.dumps(side[key]) if key in side else "unset" for side in (before, after)]
        late = " (takes effect at the next dop resume)" if key.split(".")[0] in _BUILT_AT_START else ""
        lines.append(f"{key}: {shown[0]} -> {shown[1]}{late}")
    return lines


class PolicyRouter:
    """Stateful internal router driven by `PolicySpec`."""

    name = "default"

    def __init__(
        self,
        spec: PolicySpec,
        *,
        clock: Callable[[], float] = time.time,
        adapter_of: Callable[[str], RunnerAdapter | None] = adapter_for,
        route_override: RouteOverride | None = None,
    ) -> None:
        self.spec = _with_stop_at(spec, route_override)
        self._policy = spec  # as the file states it, before `--stop-at`
        # `--prefer` and `--route`: replace the policy's routes and preference for the first choice
        # of an account in this run, a session that has an account never reads them;
        # `--allow-harness`: lets the routes take the opt_in accounts of those harnesses;
        # `--stop-at`: replaces the accounts' stop_at thresholds in `self.spec`;
        # `--on-busy`: replaces the policy's and the routes' on_busy
        self.route_override = route_override
        self._clock = clock
        self._adapter_of = adapter_of
        self._state: dict[str, _AccountRuntimeState] = {
            account_name: _AccountRuntimeState() for account_name in spec.accounts
        }
        self._release_waiters: list[asyncio.Future[None]] = []
        # the slots of the machine this process holds for its sessions, per account
        self._slots = slots.machine_slots()
        self._held: dict[str, list[tuple[LockHolder | None, slots.Slot]]] = {}
        self._poller: asyncio.Task[None] | None = None  # wakes the waiters for slots others can free

    def update_policy(self, spec: PolicySpec) -> list[str]:
        """Route by `spec` from now on, the run's CLI overrides still over it, and return each value
        that changed. Sessions that run keep their account and slot.

        Raises:
            ValueError: `spec` drops an account of the run or moves it to another harness, which a
                session of the run may hold.
        """
        for name, account in self.spec.accounts.items():
            new = spec.accounts.get(name)
            if new is None or new.harness != account.harness:
                what = "is gone" if new is None else f"moves to harness '{new.harness}'"
                raise ValueError(f"account '{name}' {what}; stop the wave and dop resume it to take that")
        changes = policy_changes(self._policy, spec)
        self._policy = spec
        self.spec = _with_stop_at(spec, self.route_override)
        for name in spec.accounts:
            self._state.setdefault(name, _AccountRuntimeState())
        self._wake()
        return changes

    def routes_automatically(self, account: AccountSpec) -> bool:
        """Whether an automatic route may take `account`: every account but an `opt_in` one whose
        harness the run does not allow (`--allow-harness`)."""
        allowed = self.route_override.allow_harnesses if self.route_override is not None else []
        return not account.opt_in or account.harness in allowed

    def default_model(self, harness: str) -> str:
        """The default model `harness`'s adapter declares, else `UNKNOWN_HARNESS_MODEL`."""
        return getattr(self._adapter_of(harness), "default_model", None) or UNKNOWN_HARNESS_MODEL

    def resolve_route(self, req: RouteRequest) -> tuple[str | None, list[str], Prefer]:
        """The route a fresh session of `req` takes: its key, its accounts in list order and its
        preference.

        The key is the first of `<kind>:<tier>` and `<kind>` that names a route in policy.yaml or
        in the run's override; None when none does and the policy routes no tier of the kind at
        all, and the route is every account in declaration order. The override replaces the
        accounts: with the entry under the key, else under the key's kind, else under `*`. Without
        a `--route` override, an `after` branch matching `req.after_account` supplies the accounts
        and its `prefer` (falling back to the route's `prefer`, then `policy.prefer`), and the key is
        `<key> (after <account>)`. The preference is the first of the override entry's, `--prefer`,
        the `after` branch's, the route's own and `policy.prefer`.

        Raises:
            NoRoute: the policy routes the kind, but no route covers the tier, or the node has no tier
                and the policy declares no `<kind>` route.
        """
        routes = self.spec.routes
        override = self.route_override
        entries = override.routes if override is not None else {}
        composite = f"{req.kind}:{req.tier}" if req.tier else None
        key = next((k for k in (composite, req.kind) if k and (k in routes or k in entries)), None)
        if key is None:
            self.spec.route_for(req.kind, req.tier)  # raises NoRoute when the policy routes the kind
        route = self._route_of(key, after_account=req.after_account)
        return (route.key if key is not None else None), route.accounts, route.prefer

    def resolve_after_account(self, value: str | None) -> str | None:
        """Resolve an `after_account` hint (an account name or a model name from `impl-model:<value>`)
        to a configured account name in `self.spec.accounts`, or None when nothing matches."""
        return next(iter(self._accounts_of_hint(value)), None) if value else None

    def impl_model_problem(self, req: RouteRequest) -> str | None:
        """Why the `impl-model:` value in `req.after_account` picks no `after` branch or an arbitrary
        one: no account matches it, or several declare the model. None when it names one account,
        or when the request's route has no `after` branches or a `--route` override replaces it."""
        if not req.after_account:
            return None
        try:
            key, effective = self._resolve_effective(req)
        except NoRoute:
            return None
        route = self.spec.routes.get(key.split(" (after ", 1)[0]) if key else None
        if route is None or not route.after or effective.accounts_from == "--route":
            return None
        names = self._accounts_of_hint(req.after_account)
        if not names:
            return "names no account and no model of an account in policy.yaml; the route's own accounts apply"
        if len(names) > 1:
            return f"names a model of several accounts ({', '.join(names)}); '{names[0]}' applies"
        return None

    def _accounts_of_hint(self, value: str) -> list[str]:
        """The account `value` names, else the accounts that declare the model `value` for the kind
        `task`, else those that declare it for any kind."""
        if value in self.spec.accounts:
            return [value]

        def _entry_model(entry: str | ModelEntry) -> str:
            return entry.model if isinstance(entry, ModelEntry) else entry

        def _matches_kind(account: AccountSpec, kind: str) -> bool:
            by_kind = account.models.get(kind)
            if by_kind is None:
                return False
            entries = by_kind.values() if isinstance(by_kind, dict) else (by_kind,)
            return any(_entry_model(e) == value for e in entries)

        accounts = self.spec.accounts.items()
        return [name for name, account in accounts if _matches_kind(account, "task")] or [
            name for name, account in accounts if any(_matches_kind(account, kind) for kind in account.models)
        ]

    def _entry_of(self, key: str | None) -> RouteOverrideEntry | None:
        """The override entry that replaces the route `key` (None: no route): the one under the key,
        else under its kind (`<kind>` of `<kind>:<tier>`), else under `*`; None without one."""
        entries = self.route_override.routes if self.route_override is not None else {}
        if key is None:
            return entries.get(ALL_ROUTES)
        return entries.get(key) or entries.get(key.partition(":")[0]) or entries.get(ALL_ROUTES)

    def _route_of(self, key: str | None, *, after_account: str | None = None) -> EffectiveRoute:
        """The route `key` (None: no route) as the run takes it: its accounts, preference and
        `on_busy` with the override applied, and where each comes from."""
        override = self.route_override
        route = self.spec.routes.get(key) if key is not None else None
        entry = self._entry_of(key)
        resolved_after = self.resolve_after_account(after_account) if entry is None and route is not None else None
        branch = (
            route.after.get(resolved_after)
            if entry is None and route is not None and resolved_after is not None
            else None
        )
        accounts = list(
            entry.accounts
            if entry is not None
            else branch.accounts
            if branch is not None
            else route.accounts
            if route is not None
            else self.spec.accounts
        )
        fallback = list(
            []
            if entry is not None
            else branch.fallback
            if branch is not None
            else route.fallback
            if route is not None
            else []
        )
        if entry is not None and entry.prefer:
            prefer, prefer_from = entry.prefer, "--route"
        elif override is not None and override.prefer:
            prefer, prefer_from = override.prefer, "--prefer"
        elif branch is not None and branch.prefer:
            prefer, prefer_from = branch.prefer, "route"
        elif route is not None and route.prefer:
            prefer, prefer_from = route.prefer, "route"
        else:
            prefer, prefer_from = self.spec.policy.prefer, "policy.prefer"
        on_busy: OnBusy
        if override is not None and override.on_busy:
            on_busy, on_busy_from = override.on_busy, "--on-busy"
        elif branch is not None and branch.on_busy:
            on_busy, on_busy_from = branch.on_busy, "route"
        elif route is not None and route.on_busy:
            on_busy, on_busy_from = route.on_busy, "route"
        else:
            on_busy, on_busy_from = self.spec.policy.on_busy, "policy.on_busy"
        effective_key = (
            f"{key} (after {resolved_after})" if key is not None and branch is not None else (key or ALL_ROUTES)
        )
        return EffectiveRoute(
            key=effective_key,
            accounts=accounts,
            prefer=prefer,
            accounts_from="--route" if entry is not None else "route" if route is not None else "all accounts",
            prefer_from=prefer_from,
            on_busy=on_busy,
            on_busy_from=on_busy_from,
            fallback=fallback,
        )

    def _resolve_effective(self, req: RouteRequest) -> tuple[str | None, EffectiveRoute]:
        """Resolve `req` to `(key, EffectiveRoute)` (key is None when no route covers the kind)."""
        routes = self.spec.routes
        override = self.route_override
        entries = override.routes if override is not None else {}
        composite = f"{req.kind}:{req.tier}" if req.tier else None
        key = next((k for k in (composite, req.kind) if k and (k in routes or k in entries)), None)
        if key is None:
            self.spec.route_for(req.kind, req.tier)  # raises NoRoute when the policy routes the kind
        effective = self._route_of(key, after_account=req.after_account)
        return (effective.key if key is not None else None), effective

    def effective_routes(self) -> list[EffectiveRoute]:
        """Every route policy.yaml defines or the override names, with the override applied, then
        `*` as the route of a request no route matches when the override names accounts for `*`."""
        override = self.route_override
        entries = override.routes if override is not None else {}
        keys = [*self.spec.routes, *(k for k in entries if k != ALL_ROUTES and k not in self.spec.routes)]
        rows: list[EffectiveRoute] = []
        for key in keys:
            rows.append(self._route_of(key))
            if key in self.spec.routes and self._entry_of(key) is None:
                for prev_account in self.spec.routes[key].after:
                    rows.append(self._route_of(key, after_account=prev_account))
        if ALL_ROUTES in entries:
            rows.append(self._route_of(None))
        return rows

    def route_for(self, req: RouteRequest) -> tuple[list[str], Prefer]:
        """The route's accounts in list order and its preference (`resolve_route`).

        Raises:
            NoRoute: no route covers the request's kind and tier.
        """
        _, accounts, prefer = self.resolve_route(req)
        return accounts, prefer

    def routed_accounts(self) -> set[str] | None:
        """The accounts the run's route override leaves: those its entries name, and an enabled
        experiment's arms; None when the override has no `*` entry, so every route keeps its own."""
        override = self.route_override
        if override is None or ALL_ROUTES not in override.routes:
            return None
        names = {name for route in override.routes.values() for name in route.accounts}
        for exp in self.spec.experiments.values():
            if exp.enabled:
                names.update(arm.account for arm in exp.arms.values() if arm.account)
        return names

    def candidates_for(self, req: RouteRequest) -> list[str]:
        """Ordered candidate account names for automatic routing (held-back `opt_in` accounts excluded)."""
        accounts = self.spec.accounts
        try:
            raw, _ = self.route_for(req)
        except NoRoute:
            return []

        return [name for name in raw if name in accounts and self.routes_automatically(accounts[name])]

    def all_candidates_for(self, req: RouteRequest) -> list[str]:
        """Every automatic candidate account that may serve `req`, including the route's `fallback`
        and all of its `after` branches (unless a `--route` override replaces the route)."""
        accounts = self.spec.accounts
        try:
            key, effective = self._resolve_effective(req)
        except NoRoute:
            return []
        names: list[str] = list(effective.accounts)
        if effective.accounts_from != "--route":
            names.extend(effective.fallback)
            base_key = key.split(" (after ", 1)[0] if key else None
            route = self.spec.routes.get(base_key) if base_key else None
            if route is not None:
                for branch in route.after.values():
                    names.extend(branch.accounts)
                    names.extend(branch.fallback)
        seen: list[str] = []
        for name in names:
            if name in accounts and self.routes_automatically(accounts[name]) and name not in seen:
                seen.append(name)
        return seen

    def model_for(self, account_name: str, req: RouteRequest, arm_model: str | None = None) -> str:
        if req.model_override:
            return req.model_override
        if arm_model:
            return arm_model
        account = self.spec.accounts[account_name]
        return account.model_of(req.kind, req.tier) or self.default_model(account.harness)

    def effort_for(self, account_name: str, req: RouteRequest, arm_model: str | None = None) -> str | None:
        """The effort of the account's model entry for `req`; None when the model the session runs
        is not the entry's (`model_override`, an arm's `model`)."""
        if req.model_override or arm_model:
            return None
        return self.spec.accounts[account_name].effort_of(req.kind, req.tier)

    def session_model(
        self, harness: str, model: str, req: RouteRequest, effort: str | None = None
    ) -> tuple[str, str | None]:
        """The model and the effort a session runs with. `effort` is the one of the account's model
        entry. An adapter that reads the effort from the model name (`split_effort`) splits it off:
        the rest is the model, and the effort is the entry's, else the suffix. Otherwise the model
        stays and the effort is the requested one, else the entry's, else the adapter's default for
        the node's tier; None when there is no model or the adapter says the model name fixes the
        effort. A harness whose adapter is not installed gets only a requested or an entry's
        effort."""
        adapter = self._adapter_of(harness)
        split = getattr(adapter, "split_effort", None)
        if model and split is not None:
            base, fixed = split(model)
            if fixed:
                return base, effort or fixed
        fixes = getattr(adapter, "fixes_effort", None)
        if not model or (fixes is not None and fixes(model)):
            return model, None
        if req.effort_override or effort:
            return model, req.effort_override or effort
        default = getattr(adapter, "default_effort", None)
        if default is None:
            return model, None
        return model, default(req.tier)

    def rate_of(self, account_name: str, *, probe: bool = True) -> RateWindow | None:
        """The account's window. With a `quota_bucket`: the live window its harness adapter reads
        for that bucket, else the last window its sessions reported. Without: the last window its
        sessions reported, else the window the adapter reads before any session reported one.

        Without `probe` no adapter is asked: a live window is the one read last."""
        account = self.spec.accounts.get(account_name)
        st = self._state.get(account_name)
        if account is None or st is None:
            return None
        if account.quota_bucket:
            live = self._live_window(account_name, account) if probe else st.live
            if live is not None:
                st.rate = live
                return live
            return st.rate
        if st.rate is not None:
            return st.rate
        return self._live_window(account_name, account) if probe else st.live

    async def refresh_windows(self) -> None:
        """Read the live window of every account `rate_of` takes one for, each in a worker thread:
        a read whose cache expired blocks for as long as the adapter's probe runs."""
        for name, account in self.spec.accounts.items():
            if account.quota_bucket or self._state[name].rate is None:
                await asyncio.to_thread(self._live_window, name, account)

    def _live_window(self, account_name: str, account: AccountSpec) -> RateWindow | None:
        """`read_usage(quota_bucket)` of the account harness's adapter; None when the adapter is
        not installed, has no `read_usage`, or the read fails. A failed read logs one warning
        naming the account and the adapter's reason; the same reason again logs none until a
        read succeeds."""
        read = getattr(self._adapter_of(account.harness), "read_usage", None)
        if not callable(read):
            return None
        st = self._state[account_name]
        try:
            window = cast(RateWindow | None, read(account.quota_bucket))
        except Exception as exc:  # noqa: BLE001 - a failing quota probe leaves the reported window
            if st.usage_warning != str(exc):
                st.usage_warning = str(exc)
                log.warning("account '%s': no live quota window: %s", account_name, exc)
            st.live = None
            return None
        st.usage_warning = None
        st.live = window
        return window

    def usage_note(self, account_name: str) -> str | None:
        """Why the account reads no live window: its harness adapter is not installed, or is
        installed but cannot be built without arguments."""
        account = self.spec.accounts.get(account_name)
        if account is None or self._adapter_of(account.harness) is not None:
            return None
        if account.harness in available_harnesses():
            return f"harness '{account.harness}' adapter cannot be built: no live quota"
        return f"harness '{account.harness}' not installed: no live quota"

    def _block_of(
        self, account_name: str, now_s: float, *, allow_opt_in: bool = False, probe: bool = True
    ) -> _BlockInfo:
        return self._block_and_rate(account_name, now_s, allow_opt_in=allow_opt_in, probe=probe)[0]

    def _block_and_rate(
        self, account_name: str, now_s: float, *, allow_opt_in: bool = False, probe: bool = True
    ) -> tuple[_BlockInfo, RateWindow | None]:
        """The account's block and the window it was judged by; no window for a block that needs none.

        A limit cooldown and a spent window both block; the one that ends later is the account's block."""
        account = self.spec.accounts.get(account_name)
        st = self._state.get(account_name)
        if account is None or st is None:
            return _BlockInfo(
                blocked=True,
                until=now_s + FALLBACK_COOLDOWN_SECONDS,
                reason=f"unknown account '{account_name}'",
            ), None
        if not allow_opt_in and not self.routes_automatically(account):
            return _BlockInfo(
                blocked=True,
                until=now_s + FALLBACK_COOLDOWN_SECONDS,
                reason=f"opt_in account, and the run does not allow its harness (--allow-harness {account.harness})",
            ), None
        rate = self.rate_of(account_name, probe=probe)
        block = evaluate_rate_block(rate, account, now_s)
        if st.cooldown_until > now_s and not (block.blocked and block.until > st.cooldown_until):
            block = _BlockInfo(
                blocked=True,
                until=st.cooldown_until,
                reason=st.cooldown_reason or "limit cooldown",
            )
        return block, rate

    def experiment_for(
        self, req: RouteRequest
    ) -> tuple[str, str, ExperimentArmSpec, str] | None:
        """`(experiment, arm, arm_spec, on_limit)` deterministically assigned to `req.task_id`."""
        if not req.task_id:
            return None
        for exp_name in self.experiments_of(req):
            exp = self.spec.experiments[exp_name]
            arm_name = assign_experiment_arm(req.task_id, exp.arms)
            return exp_name, arm_name, exp.arms[arm_name], exp.on_limit
        return None

    def arms_of_task(self, task_id: str) -> tuple[tuple[str, str], ...]:
        """`(experiment, arm)` of every enabled experiment, in policy order: the arm each assigns
        `task_id` for whatever kind and tier of node it applies to. A node's tier comes from its
        module's `requires`, so any experiment can apply to a node of any task."""
        return tuple(
            (name, assign_experiment_arm(task_id, exp.arms))
            for name, exp in self.spec.experiments.items()
            if exp.enabled
        )

    def experiments_of(self, req: RouteRequest) -> list[str]:
        """The enabled experiments whose `applies_to` names `req`'s `<kind>:<tier>` or `<kind>`, in
        policy order; a task takes its arm in the first of them (`experiment_for`)."""
        composite = f"{req.kind}:{req.tier}" if req.tier else req.kind
        return [
            name
            for name, exp in self.spec.experiments.items()
            if exp.enabled and exp.applies_to in {composite, req.kind}
        ]

    def pick(self, req: RouteRequest, *, holder: LockHolder | None = None) -> RouteDecision:
        """Pick and reserve an account according to experiments, quotas, caps, and spreading. `holder`
        names the run and node of the reservation to the processes that wait for the account."""
        return self._pick_internal(req, reserve=True, harness_override=None, holder=holder)

    def preview(
        self,
        req: RouteRequest,
        *,
        harness_override: str | None = None,
    ) -> RouteDecision:
        """Read-only routing preview (does not increment `active` reservations)."""
        return self._pick_internal(req, reserve=False, harness_override=harness_override)

    def pick_with_override(
        self,
        req: RouteRequest,
        harness_override: str | None,
        *,
        reserve: bool = True,
        holder: LockHolder | None = None,
        probe: bool = True,
    ) -> RouteDecision:
        """Pick a route, honoring an explicit CLI `--harness` override (its `opt_in` accounts included).
        Without `probe` no adapter is asked for a quota window (`rate_of`)."""
        return self._pick_internal(
            req, reserve=reserve, harness_override=harness_override, holder=holder, probe=probe
        )

    def _pick_internal(
        self,
        req: RouteRequest,
        *,
        reserve: bool,
        harness_override: str | None,
        holder: LockHolder | None = None,
        probe: bool = True,
    ) -> RouteDecision:
        now_s = self._clock()

        if harness_override:
            return self._pick_explicit_harness(
                req,
                harness_override=harness_override,
                now_s=now_s,
                reserve=reserve,
                holder=holder,
                probe=probe,
            )

        # 1. Check active A/B experiment first
        exp_match = self.experiment_for(req)
        if exp_match is not None:
            exp_name, arm_name, arm, on_limit = exp_match
            account = self.spec.accounts[arm.account]
            st = self._state[arm.account]
            block = self._block_of(arm.account, now_s, allow_opt_in=False, probe=probe)
            if not block.blocked:
                model = self.model_for(arm.account, req, arm_model=arm.model)
                effort = self.effort_for(arm.account, req, arm_model=arm.model)
                model, effort = self.session_model(account.harness, model, req, effort)
                full = account.max_concurrent is not None and st.active >= account.max_concurrent
                if full or (reserve and not self._reserve(arm.account, holder)):
                    return BusyDecision(
                        full=(arm.account,),
                        account=arm.account,
                        harness=account.harness,
                        model=model,
                        effort=effort,
                        flow_override=arm.flow,
                        experiment=exp_name,
                        arm=arm_name,
                        busy=True,
                        reason=f"{arm.account}: max_concurrent ({account.max_concurrent}) reached",
                    )
                return RouteDecision(
                    account=arm.account,
                    harness=account.harness,
                    model=model,
                    effort=effort,
                    flow_override=arm.flow,
                    experiment=exp_name,
                    arm=arm_name,
                )
            if on_limit == "wait":
                wait_s = max(0, math.ceil(block.until - now_s))
                return RouteDecision(
                    experiment=exp_name,
                    arm=arm_name,
                    wait_seconds=wait_s,
                    wait_account=arm.account,
                    reason=f"{arm.account}: {block.reason}",
                )
            # on_limit == "fallback": fall through to candidate accounts

        # 2. Candidate account selection
        try:
            route, effective = self._resolve_effective(req)
        except NoRoute as exc:
            return RouteDecision(refused=True, reason=str(exc))
        raw, prefer = effective.accounts, effective.prefer
        candidates = [
            name for name in raw if name in self.spec.accounts and self.routes_automatically(self.spec.accounts[name])
        ]
        fallback_candidates = [
            name
            for name in effective.fallback
            if name in self.spec.accounts and self.routes_automatically(self.spec.accounts[name])
        ]
        held = [
            n
            for n in (*raw, *effective.fallback)
            if n in self.spec.accounts and not self.routes_automatically(self.spec.accounts[n])
        ]
        if not candidates and not fallback_candidates and held:
            harnesses = sorted({self.spec.accounts[n].harness for n in held})
            where = f"the route '{route}'" if route else "the fallback to every account"
            return RouteDecision(
                refused=True,
                reason=(
                    f"{where} has only opt_in accounts ({', '.join(held)}), "
                    f"and the run allows none of their harnesses: "
                    + ", ".join(f"--allow-harness {h}" for h in harnesses)
                ),
            )
        primary = self._select_from_accounts(
            candidates,
            req=req,
            now_s=now_s,
            reserve=reserve,
            allow_opt_in=False,
            prefer=prefer,
            on_busy=effective.on_busy,
            route=route,
            holder=holder,
            probe=probe,
        )
        if primary.account is not None and not primary.busy and primary.wait_seconds is None:
            return primary
        if primary.busy and effective.on_busy == "wait":
            return primary  # an account of the route has quota left: the fallback is for blocked ones
        if fallback_candidates:
            fb = self._select_from_accounts(
                fallback_candidates,
                req=req,
                now_s=now_s,
                reserve=reserve,
                allow_opt_in=False,
                prefer=prefer,
                on_busy=effective.on_busy,
                route=route,
                holder=holder,
                probe=probe,
            )
            if fb.account is not None and not fb.busy and fb.wait_seconds is None:
                return fb.model_copy(update={"fallback": True, "reason": primary.reason})
            if not primary.busy and fb.busy:
                return fb
            if isinstance(primary, BusyDecision) and isinstance(fb, BusyDecision):
                return primary.model_copy(update={"full": (*primary.full, *fb.full)})
            if (
                primary.wait_seconds is not None
                and fb.wait_seconds is not None
                and fb.wait_seconds < primary.wait_seconds
            ):
                return fb
        return primary

    def _pick_explicit_harness(
        self,
        req: RouteRequest,
        *,
        harness_override: str,
        now_s: float,
        reserve: bool,
        holder: LockHolder | None,
        probe: bool,
    ) -> RouteDecision:
        matching_accounts = [
            name
            for name, account in self.spec.accounts.items()
            if account.harness == harness_override
        ]
        if matching_accounts:
            # Order by route preference first, then policy declaration order
            preferred = [p for p in self.candidates_for(req) if p in matching_accounts]
            ordered = preferred + [p for p in matching_accounts if p not in preferred]
            try:
                route, effective = self._resolve_effective(req)
            except NoRoute:
                route, effective = None, self._route_of(None)  # the override takes the accounts of its harness anyway
            return self._select_from_accounts(
                ordered,
                req=req,
                now_s=now_s,
                reserve=reserve,
                allow_opt_in=True,
                prefer=effective.prefer,
                on_busy=effective.on_busy,
                route=route,
                holder=holder,
                probe=probe,
            )

        # Direct CLI harness override with no account entry in policy.yaml
        model = req.model_override or self.default_model(harness_override)
        model, effort = self.session_model(harness_override, model, req)
        return RouteDecision(
            account=None,
            harness=harness_override,
            model=model,
            effort=effort,
            reason=f"explicit --harness {harness_override}",
        )

    def _select_from_accounts(
        self,
        candidates: list[str],
        *,
        req: RouteRequest,
        now_s: float,
        reserve: bool,
        allow_opt_in: bool,
        prefer: Prefer,
        on_busy: OnBusy,
        route: str | None = None,
        holder: LockHolder | None = None,
        probe: bool = True,
    ) -> RouteDecision:
        """Choose among the candidates that are neither blocked nor full by `prefer`, ties by
        candidate order; an account whose utilization is unknown counts as full headroom under
        `most-headroom` and as none under `least-headroom`. With `on_busy: wait` and `prefer: order`
        the first candidate that is not blocked is the only choice: while it is full, the decision
        is to wait for it."""
        first_only = prefer == "order" and on_busy == "wait"
        eligible: list[tuple[float, int, str]] = []
        busy_accounts: list[str] = []
        blocked_accounts: list[tuple[float, str, str]] = []

        for idx, name in enumerate(candidates):
            if first_only and (eligible or busy_accounts):
                break
            account = self.spec.accounts[name]
            st = self._state[name]
            block, rate = self._block_and_rate(name, now_s, allow_opt_in=allow_opt_in, probe=probe)
            if block.blocked:
                blocked_accounts.append((block.until, name, block.reason or "blocked"))
                continue
            if account.max_concurrent is not None and st.active >= account.max_concurrent:
                busy_accounts.append(name)
                continue
            rank: float = 0.0
            if prefer == "least-busy":
                rank = self._in_use(name)
            elif prefer in ("least-headroom", "most-headroom"):
                room = headroom_of(rate, account, now_s)
                if prefer == "least-headroom":
                    rank = 0.0 if room is None else room
                else:
                    rank = -(min(account.stop_at.at(now_s)) if room is None else room)
            eligible.append((rank, idx, name))

        for _, _, chosen in sorted(eligible):
            account = self.spec.accounts[chosen]
            model = self.model_for(chosen, req)
            model, effort = self.session_model(account.harness, model, req, self.effort_for(chosen, req))
            # other processes may hold every slot of an account this one has room on
            if reserve and not self._reserve(chosen, holder):
                busy_accounts.append(chosen)
                continue
            return RouteDecision(
                account=chosen,
                harness=account.harness,
                model=model,
                effort=effort,
                route=route,
                prefer=prefer,
            )

        if busy_accounts:
            busy_accounts.sort(key=candidates.index)
            return BusyDecision(
                busy=True,
                reason=f"accounts at max_concurrent: {', '.join(busy_accounts)}",
                full=tuple(busy_accounts),
            )

        if blocked_accounts:
            blocked_accounts.sort(key=lambda item: item[0])
            soonest_until, account_name, reason = blocked_accounts[0]
            wait_s = max(0, math.ceil(soonest_until - now_s))
            return RouteDecision(
                wait_seconds=wait_s,
                wait_account=account_name,
                reason=f"{account_name}: {reason}",
            )

        return RouteDecision(
            wait_seconds=FALLBACK_COOLDOWN_SECONDS,
            reason="no eligible accounts configured",
        )

    def now(self) -> float:
        """The router's clock, in epoch seconds."""
        return self._clock()

    def has_account(self, account_name: str) -> bool:
        """Whether the policy defines `account_name`."""
        return account_name in self.spec.accounts

    def block_of(self, account_name: str, *, probe: bool = True) -> tuple[bool, int | None, str | None]:
        """`(blocked, wait_seconds, reason)` of one account right now (cooldown or quota); without
        `probe`, judged by the window already known."""
        now_s = self._clock()
        block = self._block_of(account_name, now_s, allow_opt_in=True, probe=probe)
        if not block.blocked:
            return False, None, None
        return True, max(0, math.ceil(block.until - now_s)), block.reason

    def try_reserve(self, account_name: str, *, holder: LockHolder | None = None) -> bool:
        """Reserve a slot on a sticky account (a resumed node never re-routes); False while the account is
        at `max_concurrent`. Checking and reserving is one step, so two lanes never take one slot."""
        if account_name not in self.spec.accounts:
            return True
        return self._reserve(account_name, holder)

    def _reserve(self, account_name: str, holder: LockHolder | None) -> bool:
        """Count one more session on the account, while this process and, with a `max_concurrent`,
        every dop process of the machine together stay within it."""
        cap = self.spec.accounts[account_name].max_concurrent
        st = self._state[account_name]
        if cap is not None:
            if st.active >= cap:
                return False
            if self._slots is not None:
                slot = self._slots.take("account", account_name, cap, holder)
                if slot is None:
                    return False
                self._held.setdefault(account_name, []).append((holder, slot))
        st.active += 1
        return True

    def release(self, account: str, *, holder: LockHolder | None = None) -> None:
        """End the reservation `holder` made on `account`."""
        st = self._state.get(account)
        if st is not None and st.active > 0:
            st.active -= 1
        if held := self._held.get(account):
            index = next((i for i, (by, _) in enumerate(held) if by == holder), len(held) - 1)
            held.pop(index)[1].release()
        self._wake()

    def _wake(self) -> None:
        waiters, self._release_waiters = self._release_waiters, []
        for fut in waiters:
            if not fut.done():
                fut.set_result(None)

    async def wait_for_release(self) -> bool:
        """Wait until some lane releases a slot (`release`) or, with slots other processes can free,
        until it is time to try again; the caller then picks again.

        Returns:
            Whether that pick reads the quota windows itself (`probe`). With slots of the machine it
            does not: it would run a runner's blocking probe on the event loop at every try. The
            windows are then read in worker threads while anyone waits.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._release_waiters.append(fut)
        poller = self._poller
        if self._slots is not None and (poller is None or poller.done() or poller.get_loop() is not loop):
            self._poller = loop.create_task(self._poll())
        await fut
        return self._slots is None

    async def _poll(self) -> None:
        """While lanes wait, every `slots.POLL_S`: read the quota windows off the event loop, then
        wake them all, so they try again in the order they came."""
        while self._release_waiters:
            await asyncio.sleep(slots.POLL_S)
            if self._release_waiters:
                with contextlib.suppress(Exception):  # the waiters wake whatever a read does
                    await self.refresh_windows()
                self._wake()

    def slot_holders(self, names: Sequence[str]) -> list[LockHolder] | None:
        """The runs that hold the machine's slots of the accounts `names`; None when no slot of them
        is held on the machine, so a wait for one counts within this process."""
        machine = self._slots
        if machine is None:
            return None
        shared = [n for n in names if self.spec.accounts[n].max_concurrent is not None and machine.held("account", n)]
        if not shared:
            return None
        return [h for name in shared for h in machine.holders("account", name)]

    def _shared(self, account_name: str) -> slots.MachineSlots | None:
        """The machine's slots when they count the account's sessions."""
        if self._slots is None or self._slots.failed or self.spec.accounts[account_name].max_concurrent is None:
            return None
        return self._slots

    def _in_use(self, account_name: str) -> int:
        """The sessions on the account: this process's and, where the slots count them, those of every
        dop process of the machine."""
        active = self._state[account_name].active
        machine = self._shared(account_name)
        return active if machine is None else max(active, machine.held("account", account_name))

    def report_rate(self, account: str, window: RateWindow) -> None:
        st = self._state.get(account)
        if st is not None:
            st.rate = window

    def limit_reset(self, account_name: str, window: RateWindow | None) -> int | None:
        """The reset (epoch seconds) of the window that blocks an account whose session ended on a
        limit, judged from `window`, else from the account's window (`rate_of`). With no window
        blocking by it, the first reset it names; None when it names none."""
        account = self.spec.accounts.get(account_name)
        window = window or self.rate_of(account_name)
        if account is None or window is None:
            return None
        block = evaluate_rate_block(window, account, self._clock(), margin_s=0)
        if block.blocked:
            return int(block.until)
        return window.five_hour_resets_at or window.seven_day_resets_at

    def report_limit(self, account: str, resets_at: int | None = None) -> None:
        st = self._state.get(account)
        if st is None:
            return
        now_s = self._clock()
        if resets_at is not None and resets_at > now_s:
            until = float(resets_at + RESET_MARGIN_SECONDS)
        else:
            until = now_s + FALLBACK_COOLDOWN_SECONDS
        st.cooldown_until = max(st.cooldown_until, until)
        st.cooldown_reason = "rate limit exit"

    def account_statuses(self, *, probe: bool = True) -> list[AccountStatus]:
        """Return read-only status snapshots for every configured account; without `probe`, from
        the windows already known (`rate_of`)."""
        now_s = self._clock()
        statuses: list[AccountStatus] = []
        for name, account in self.spec.accounts.items():
            block = self._block_and_rate(name, now_s, allow_opt_in=True, probe=probe)[0]
            rate = self.rate_of(name, probe=probe)
            stop_five_hour, stop_seven_day = account.stop_at.at(now_s)
            wait_s = max(0, math.ceil(block.until - now_s)) if block.blocked else None
            resets_at = math.ceil(block.until) if block.blocked and block.until > 0 else None
            statuses.append(
                AccountStatus(
                    name=name,
                    harness=account.harness,
                    quota_bucket=account.quota_bucket,
                    active=self._in_use(name),
                    max_concurrent=account.max_concurrent,
                    shared=self._shared(name) is not None,
                    five_hour_util=rate.five_hour_util if rate else None,
                    five_hour_resets_at=rate.five_hour_resets_at if rate else None,
                    seven_day_util=rate.seven_day_util if rate else None,
                    seven_day_resets_at=rate.seven_day_resets_at if rate else None,
                    stop_five_hour=stop_five_hour,
                    stop_seven_day=stop_seven_day,
                    blocked=block.blocked,
                    reason=block.reason,
                    wait_seconds=wait_s,
                    resets_at=resets_at,
                    usage_note=self.usage_note(name),
                )
            )
        return statuses


def accounts_cap(router: PolicyRouter | None, harness_override: str | None = None) -> int | None:
    """The matching accounts' combined `max_concurrent` when every matching account declares one,
    else None (no cap). With `harness_override`, only accounts of that harness match (so an
    override with no matching account stays uncapped); otherwise all accounts an automatic route
    may take match (`PolicyRouter.routes_automatically`). Without `harness_override`, a route override with a `*` entry leaves only the
    accounts it names (`PolicyRouter.routed_accounts`)."""
    if router is None:
        return None
    routed = None if harness_override else router.routed_accounts()
    caps = [
        p.max_concurrent
        for name, p in router.spec.accounts.items()
        if (p.harness == harness_override if harness_override else router.routes_automatically(p))
        and (routed is None or name in routed)
    ]
    if not caps or any(c is None for c in caps):
        return None
    return sum(c for c in caps if c is not None)
