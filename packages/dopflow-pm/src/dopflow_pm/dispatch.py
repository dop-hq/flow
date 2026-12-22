"""Opt-in Stage 3 bounded task dispatch (ADR-0009 Branch E).

Promotes dispatch-ready `To Do` tasks from the operator-approved active milestone to `Ready`
when intake is empty or active lanes are in verification, enforcing WIP/batch caps, per-window
dispatch budget, non-`opt_in` quota headroom, stop-on-red, and operator notification.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dopflow_pm.config import PmConfig


@dataclass(frozen=True)
class AccountHeadroom:
    """Quota headroom snapshot for one policy account."""

    name: str
    opt_in: bool
    headroom: float  # 0.0 .. 1.0 (stop_at - utilization)


@dataclass(frozen=True)
class DispatchCandidate:
    """One board task evaluated for Stage 3 bounded dispatch."""

    task_id: str
    title: str
    status: str  # e.g. "todo", "To Do"
    milestone: str
    acceptance_criteria_count: int
    dependencies_met: bool = True
    open_questions: int = 0
    touches_adr_premise: bool = False
    modules: list[str] = field(default_factory=list)
    description: str = ""


@dataclass(frozen=True)
class DispatchContext:
    """Deterministic environment snapshot evaluated before any board write."""

    active_milestone: str
    non_goals: list[str]
    ready_count: int
    active_count: int
    active_in_verification: bool
    active_modules: set[str]
    base_green: bool
    last_wave_green: bool
    unresolved_escalation: bool
    accounts: list[AccountHeadroom]
    candidates: list[DispatchCandidate]


@dataclass(frozen=True)
class DispatchDecision:
    """Outcome of deterministic Stage 3 dispatch evaluation."""

    allowed: bool
    reason: str
    selected: list[DispatchCandidate] = field(default_factory=list)
    remaining_budget: int = 0
    should_start_wave: bool = False


class DispatchLedger:
    """Deterministic per-window dispatch counter stored outside the LLM."""

    def __init__(self, state_dir: Path) -> None:
        self._path = state_dir / "dispatch_ledger.json"

    def _load_entries(self) -> list[dict[str, str]]:
        if not self._path.is_file():
            return []
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
        return raw if isinstance(raw, list) else []

    def count_in_window(self, *, window_hours: float, now: datetime | None = None) -> int:
        """Count tasks dispatched within the trailing `window_hours` window."""
        current = now or datetime.now(UTC)
        cutoff = current - timedelta(hours=window_hours)
        count = 0
        for item in self._load_entries():
            ts_str = item.get("ts")
            if not isinstance(ts_str, str):
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
            except ValueError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if ts >= cutoff:
                count += 1
        return count

    def record(self, task_ids: list[str], *, now: datetime | None = None) -> None:
        """Append dispatched `task_ids` with timestamps."""
        if not task_ids:
            return
        current = now or datetime.now(UTC)
        entries = self._load_entries()
        for tid in task_ids:
            entries.append({"task_id": tid, "ts": current.isoformat()})
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")


def _conflicts_with_non_goal(candidate: DispatchCandidate, non_goals: list[str]) -> bool:
    haystack = f"{candidate.title}\n{candidate.description}".lower()
    for ng in non_goals:
        token = ng.strip().lower()
        if len(token) >= 6 and token in haystack:
            return True
    return False


def is_dispatch_ready(
    candidate: DispatchCandidate,
    *,
    active_milestone: str,
    non_goals: list[str],
    active_modules: set[str],
) -> bool:
    """Return `True` only when `candidate` meets every ADR-0009 dispatch-ready gate."""
    if candidate.status.strip().lower() not in {"todo", "to do"}:
        return False
    if not active_milestone or candidate.milestone.strip().lower() != active_milestone.strip().lower():
        return False
    if candidate.acceptance_criteria_count <= 0:
        return False
    if not candidate.dependencies_met:
        return False
    if candidate.open_questions > 0:
        return False
    if candidate.touches_adr_premise:
        return False
    if _conflicts_with_non_goal(candidate, non_goals):
        return False
    return not (active_modules and any(mod in active_modules for mod in candidate.modules))


def evaluate_dispatch(
    config: PmConfig,
    ctx: DispatchContext,
    *,
    state_dir: Path,
    now: datetime | None = None,
) -> DispatchDecision:
    """Deterministically evaluate whether Stage 3 bounded dispatch may promote tasks."""
    if config.stage < 3 or not config.dispatch.enabled:
        return DispatchDecision(allowed=False, reason="Stage 3 bounded dispatch is disabled (opt-in)")

    # Trigger check: intake empty OR active lanes in verification/landing with free WIP capacity
    intake_empty = ctx.ready_count == 0 and ctx.active_count == 0
    in_verification_with_room = ctx.active_count > 0 and ctx.active_in_verification
    if not (intake_empty or in_verification_with_room):
        return DispatchDecision(
            allowed=False,
            reason="Trigger not met: intake is non-empty or active lanes are not in verification",
        )

    # Stop-on-red gate
    if config.dispatch.stop_on_red and (
        not ctx.base_green or not ctx.last_wave_green or ctx.unresolved_escalation
    ):
        return DispatchDecision(
            allowed=False,
            reason="Stop-on-red active: base, last wave, or open escalation is red",
        )

    # WIP cap gate
    wip_used = ctx.active_count + ctx.ready_count
    wip_room = config.dispatch.wip_cap - wip_used
    if wip_room <= 0:
        return DispatchDecision(
            allowed=False,
            reason=f"WIP cap reached ({wip_used}/{config.dispatch.wip_cap})",
        )

    # Per-window budget gate
    ledger = DispatchLedger(state_dir)
    used_budget = ledger.count_in_window(window_hours=config.dispatch.budget_window_hours, now=now)
    budget_room = config.dispatch.budget_per_window - used_budget
    if budget_room <= 0:
        return DispatchDecision(
            allowed=False,
            reason=f"Dispatch budget exhausted ({used_budget}/{config.dispatch.budget_per_window})",
            remaining_budget=0,
        )

    # Non-opt_in quota headroom gate (never auto-dispatch onto opt_in pay-per-token accounts)
    non_opt_in = [acc for acc in ctx.accounts if not acc.opt_in]
    has_headroom = any(acc.headroom >= config.dispatch.min_quota_headroom for acc in non_opt_in)
    if not has_headroom:
        return DispatchDecision(
            allowed=False,
            reason="Insufficient quota headroom on non-opt_in accounts",
            remaining_budget=budget_room,
        )

    # Select dispatch-ready candidates up to bounded limit
    limit = min(config.dispatch.batch_cap, wip_room, budget_room)
    selected: list[DispatchCandidate] = []
    claimed_modules = set(ctx.active_modules)
    for cand in ctx.candidates:
        if len(selected) >= limit:
            break
        if is_dispatch_ready(
            cand,
            active_milestone=ctx.active_milestone,
            non_goals=ctx.non_goals,
            active_modules=claimed_modules,
        ):
            selected.append(cand)
            claimed_modules.update(cand.modules)

    if not selected:
        return DispatchDecision(
            allowed=False,
            reason="No dispatch-ready To Do tasks in active milestone",
            remaining_budget=budget_room,
        )

    remaining = budget_room - len(selected)
    should_start_wave = intake_empty and config.dispatch.start_wave
    return DispatchDecision(
        allowed=True,
        reason="ok",
        selected=selected,
        remaining_budget=remaining,
        should_start_wave=should_start_wave,
    )


def format_dispatch_notice(decision: DispatchDecision, *, milestone: str) -> str:
    """Format the operator notification required after every Stage 3 dispatch."""
    ids = ", ".join(f"`{c.task_id}`" for c in decision.selected)
    wave_note = " Starting wave." if decision.should_start_wave else ""
    return (
        f"Stage 3 dispatch: promoted {ids} to `Ready` (milestone `{milestone}`).{wave_note} "
        f"Remaining dispatch budget: {decision.remaining_budget}. "
        f"Pause further dispatch by setting `pm.dispatch.enabled: false` in `policy.yaml`."
    )


def execute_dispatch(
    config: PmConfig,
    ctx: DispatchContext,
    *,
    state_dir: Path,
    promote_fn: Callable[[str], None],
    notify_fn: Callable[[str], None],
    start_wave_fn: Callable[[], Any] | None = None,
    now: datetime | None = None,
) -> DispatchDecision:
    """Evaluate gates, promote selected tasks to `Ready`, record ledger, and notify operator."""
    decision = evaluate_dispatch(config, ctx, state_dir=state_dir, now=now)
    if not decision.allowed:
        return decision

    promoted_ids: list[str] = []
    for cand in decision.selected:
        promote_fn(cand.task_id)
        promoted_ids.append(cand.task_id)

    DispatchLedger(state_dir).record(promoted_ids, now=now)
    if decision.should_start_wave and start_wave_fn is not None:
        start_wave_fn()

    notice = format_dispatch_notice(decision, milestone=ctx.active_milestone)
    notify_fn(notice)
    return decision
