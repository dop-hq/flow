"""Edges and loops: `on_fail` and `on_findings` edges, their bounds, and the end of a findings
loop."""

from __future__ import annotations

from typing import Any, Literal

from dopflow.engine.errors import _FlowFailure, _raise_if_parked, _RunParked
from dopflow.engine.host import EngineHost
from dopflow.engine.run_state import LiveRun
from dopflow.journal import (
    EdgeTakenEvent,
    JournalEvent,
    LoopEndedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    node_key,
    standing_loop_end,
    without_stale_loop_ends,
)
from dopflow.outputs import is_findings_key
from dopflow.protocols import SEVERITY_RANK
from dopflow.schema import EdgeSpec, ModuleSpec, StepSpec

FAILURE_ERROR_MAX_CHARS = 4000


_FAILURE_KEYS = ("failure.node", "failure.error")


def truncate_tail(text: str, limit: int = FAILURE_ERROR_MAX_CHARS) -> str:
    """Keep the last `limit` characters of `text`, with a marker when something was cut."""
    if len(text) <= limit:
        return text
    cut = len(text) - limit
    return f"[... truncated: first {cut} characters omitted, showing the last {limit} ...]\n{text[-limit:]}"


def _blocking(findings: list[Any], min_severity: str) -> list[Any]:
    """Actionable findings at or above `min_severity` (high > medium > low)."""
    floor = SEVERITY_RANK[min_severity]
    return [
        f
        for f in findings
        if (f.get("actionable", True) is not False if isinstance(f, dict) else True)
        and SEVERITY_RANK.get(f.get("severity", "medium") if isinstance(f, dict) else "medium", 0) >= floor
    ]


def _findings_key(mod: ModuleSpec | None) -> str:
    """The findings output a module declares (`review.findings` when it declares none)."""
    for key in mod.outputs if mod is not None else []:
        if is_findings_key(key):
            return key
    return "review.findings"


def _attempt_findings(
    history: dict[str, Any], nid: str, attempt: int, key: str = "review.findings"
) -> list[Any] | None:
    """Findings output `key` of one attempt of node `nid`, from the task's history (None: no such attempt)."""
    parent, _, name = key.partition(".")
    entries = (history.get(parent) or {}).get(name) or []
    found = [e for e in entries if e.get("node") == nid and e.get("attempt") == attempt]
    if not found or not isinstance(found[-1].get("value"), list):
        return None
    value: list[Any] = found[-1]["value"]
    return value


def _sent_back(events: list[JournalEvent], nid: str, task_id: str | None, attempt: int) -> bool:
    """Whether the journal holds an `on_findings` edge of node `nid` taken on attempt `attempt`: after
    that attempt started and before the node started another."""
    started: int | None = None
    for ev in events:
        if isinstance(ev, NodeStartedEvent) and (ev.node_id, ev.task_id) == (nid, task_id):
            started = ev.attempt
        elif (
            isinstance(ev, EdgeTakenEvent)
            and (ev.node_id, ev.task_id, ev.edge) == (nid, task_id, "on_findings")
            and started == attempt
        ):
            return True
    return False


def _journaled_end(
    events: list[JournalEvent], nid: str, task_id: str | None, attempt: int
) -> LoopEndedEvent | None:
    """The `loop_ended` of attempt `attempt` of node `nid`, from its last start on: `dop run --run-id`
    of a completed run counts attempts from 1 again, and an end before that start is another pass's."""
    for ev in reversed(events):
        if isinstance(ev, LoopEndedEvent | NodeStartedEvent) and (ev.node_id, ev.task_id, ev.attempt) == (
            nid,
            task_id,
            attempt,
        ):
            return ev if isinstance(ev, LoopEndedEvent) else None
    return None


def _decision(end: LoopEndedEvent) -> tuple[int, str, str, str]:
    """What a loop end says: its attempt, reason, outcome and residual setting."""
    return end.attempt, end.reason, end.outcome, end.residual


class EdgeMixin(EngineHost):
    """How a `StepEngine` takes `on_fail` and `on_findings` edges and ends a findings loop.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _findings_loop_goes_on(
        self,
        run: LiveRun,
        *,
        edge: EdgeSpec,
        findings: list[Any],
        findings_key: str,
        flow_name: str,
        step: StepSpec,
        nid: str,
        nkey: str,
        attempt: int,
    ) -> bool:
        """Decide an `on_findings` edge after a review attempt that has findings.

        In order: no blocking finding lets the flow go on; stagnation (with `stop_on_stagnation`,
        judged against an attempt before whose findings this edge sent back) or an edge already taken `max` times ends the loop with the `exhausted` outcome (upgraded
        to `fail` when `fail_severity` is set and an actionable finding at or above it remains
        open); otherwise the edge is taken (True). A loop that ends journals its reason and open
        findings. A resume that comes to the attempt again journals them only when the journal's
        last `loop_ended` since the attempt started differs in reason, outcome or residual setting, or is
        missing; `_settle_loop_ends` sees to the end that stands. With outcome `fail` it then fails
        the flow as exhausted.
        """
        task, journal = run.task, run.journal
        blocking = _blocking(findings, edge.min_severity)
        reason: Literal["no_blocking", "stagnation", "max"] | None = None
        detail = ""
        if not blocking:
            reason = "no_blocking"
        else:
            # the round before this one; a failed attempt this one runs again is no round
            before = attempt - 1 - len(run.replay.rerun_attempts(nkey, attempt))
            previous = (
                _attempt_findings(journal.history(task.id), nid, before, findings_key)
                if edge.stop_on_stagnation and before > 0 and _sent_back(journal.journaled(), nid, task.id, before)
                else None
            )
            if previous is not None and len(blocking) >= len(_blocking(previous, edge.min_severity)):
                reason = "stagnation"
                detail = (
                    f"node {nid} has {len(blocking)} blocking findings, no fewer than attempt "
                    f"{before} (on_findings stopped on stagnation)"
                )
            elif run.edge_counts.get(f"{nkey}:on_findings", 0) >= edge.max:
                reason = "max"
                detail = (
                    f"node {nid} still has findings after max={edge.max} retries "
                    f"(on_findings max={edge.max} exhausted)"
                )
        if reason is None:
            run.walk_ends.pop(nkey, None)
            return True
        outcome: Literal["pass", "fail"] = "pass" if reason == "no_blocking" else edge.exhausted
        if (
            reason != "no_blocking"
            and outcome == "pass"
            and edge.fail_severity is not None
            and _blocking(findings, edge.fail_severity)
        ):
            outcome = "fail"
            detail = f"{detail}; actionable findings at or above fail_severity={edge.fail_severity} remain open"
        end = self._loop_end(
            run, flow_name=flow_name, step=step, nid=nid, attempt=attempt, reason=reason, outcome=outcome,
            findings=findings,
        )
        run.walk_ends[nkey] = end
        last = _journaled_end(journal.journaled(), nid, task.id, attempt)
        if last is None or _decision(last) != _decision(end):
            journal.append(end)
        if outcome == "fail":
            raise _FlowFailure(detail, exhausted=True, findings=findings)
        return False

    def _loop_end(
        self,
        run: LiveRun,
        *,
        flow_name: str,
        step: StepSpec,
        nid: str,
        attempt: int,
        reason: Literal["no_blocking", "stagnation", "max"],
        outcome: Literal["pass", "fail"],
        findings: list[Any],
    ) -> LoopEndedEvent:
        return LoopEndedEvent(
            node_id=nid,
            task_id=run.task.id,
            flow=flow_name,
            step_id=step.step_id,
            attempt=attempt,
            reason=reason,
            outcome=outcome,
            open_findings=findings,
            residual=self._residual_setting(step),
        )

    def _settle_loop_ends(self, run: LiveRun) -> None:
        """Journal the loop end the walk decided last, per node, when the journal shows another
        one, or a later attempt the walk did not reach. Called where the walk has passed every attempt it replays: before it runs a node
        live, and at its end. A resume under an edited workflow can decide an earlier or a later
        attempt than the standing end names; its last decision is the one that counts.

        An end that would read as stale is not journaled."""
        for end in run.walk_ends.values():
            events = run.journal.journaled()
            standing, delivered = standing_loop_end(events, end.node_id, end.task_id)
            if standing is None:
                if delivered <= end.attempt:
                    continue
            elif _decision(standing) == _decision(end):
                continue
            if without_stale_loop_ends([*events, end])[-1] is end:
                run.journal.append(end)
        run.walk_ends.clear()

    def _residual_setting(self, step: StepSpec) -> Literal["note", "ignore"]:
        mod = self.workflow.modules.get(step.use or "")
        return mod.residual_findings if mod is not None else "ignore"

    async def _take_edge(
        self,
        run: LiveRun,
        *,
        edge_kind: Literal["on_fail", "on_findings"],
        edge: EdgeSpec,
        flow_name: str,
        step: StepSpec,
        nid: str,
        nkey: str,
        cur_idx: int,
        index_by_id: dict[str, int],
        failure_msg: str,
        findings_key: str = "review.findings",
    ) -> int:
        task, outputs, edge_counts = run.task, run.outputs, run.edge_counts
        ck = f"{nkey}:{edge_kind}"
        used = edge_counts.get(ck, 0)
        if used >= edge.max:
            exhausted = f"{failure_msg} ({edge_kind} max={edge.max} exhausted)"
            if edge.park:
                raise self._park_step(run, nid, exhausted)
            raise _FlowFailure(
                exhausted,
                exhausted=True,
                findings=(outputs.get(findings_key) or []) if edge_kind == "on_findings" else [],
            )
        used += 1
        edge_counts[ck] = used
        if edge_kind == "on_fail":
            outputs["failure.node"] = nid
            outputs["failure.error"] = truncate_tail(failure_msg)
        else:
            for k in _FAILURE_KEYS:
                outputs.pop(k, None)

        # A resume re-takes each journaled edge; the journal already holds those.
        if used > run.replay.edge_counts.get(ck, 0):
            run.journal.append(
                EdgeTakenEvent(
                    node_id=nid,
                    task_id=task.id,
                    flow=flow_name,
                    step_id=step.step_id,
                    edge=edge_kind,
                    target=edge.goto or edge.call or "",
                    then=edge.then,
                    count=used,
                )
            )

        if edge.goto:
            target = node_key(f"{flow_name}/{edge.goto}", task.id)
            if edge.session is None:
                run.edge_sessions.pop(target, None)
            else:
                run.edge_sessions[target] = edge.session
            return index_by_id[edge.goto]

        assert edge.call is not None
        try:
            await self._call_target(run, edge.call, flow_name=flow_name, step=step)
        except _FlowFailure as exc:
            if not edge.park:
                raise
            raise self._park_step(
                run, nid, f"{truncate_tail(failure_msg)}\non_fail call {edge.call} failed: {exc}"
            ) from exc
        for k in _FAILURE_KEYS:  # only the call target sees the failure, not the re-run step
            outputs.pop(k, None)
        if edge.then is None:
            return cur_idx  # re-run the step that triggered `call`
        if edge.then in index_by_id:
            return index_by_id[edge.then]
        ok_then, then_out, then_err = await self._execute_module(
            run,
            flow_name=flow_name,
            step_id=edge.then,
            module_name=edge.then,
            mod=self.workflow.modules[edge.then],
        )
        _raise_if_parked(then_out, f"{flow_name}/{edge.then}")
        if not ok_then:
            raise _FlowFailure(then_err or f"then module {edge.then} failed")
        return cur_idx + 1

    async def _call_target(self, run: LiveRun, target: str, *, flow_name: str, step: StepSpec) -> None:
        """Run the module or flow an edge's `call` names; raises `_FlowFailure` when it fails."""
        if target in self.workflow.modules:
            ok_call, call_out, call_err = await self._execute_module(
                run,
                flow_name=flow_name,
                step_id=f"{step.step_id}__{target}",
                module_name=target,
                mod=self.workflow.modules[target],
            )
            _raise_if_parked(call_out, f"{flow_name}/{step.step_id}__{target}")
            if not ok_call:
                raise _FlowFailure(call_err or f"edge call {target} failed")
        elif target in self.workflow.flows:
            await self._run_flow(run, flow_name=target)

    def _park_step(self, run: LiveRun, nid: str, reason: str) -> _RunParked:
        """Journal that the run parks on the failed step `nid`, and return the park to raise."""
        run.journal.append(NodeWaitingEvent(node_id=nid, task_id=run.task.id, reason=reason, parks_step=True))
        return _RunParked(f"node {nid} parked: {reason}")
