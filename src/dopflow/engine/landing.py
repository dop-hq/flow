"""What a run writes back to the board and the lane: task transitions, attempt comments, the
residual findings note, the run summary note, and the lane's release."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from dopflow.engine.context import _nested, render_template
from dopflow.engine.errors import _RunParked
from dopflow.engine.host import EngineHost
from dopflow.engine.locks import Hold, TrackedLock
from dopflow.engine.run_files import _lane_readable
from dopflow.engine.run_state import BoardReplay, LiveRun
from dopflow.journal import (
    AttemptCommentEvent,
    BoardTransitionEvent,
    EdgeTakenEvent,
    EventJournal,
    JournalEvent,
    LandedDirtyEvent,
    LaneCommitsLeftOutEvent,
    LaneReleaseEvent,
    NodeCompletedEvent,
    NodeStartedEvent,
    NodeWaitingEvent,
    NotifierFailedEvent,
    ResidualNotePostedEvent,
    RunBase,
    RunStartedEvent,
    RunSummaryNoteEvent,
    SwitchTakenEvent,
    WhenEvaluatedEvent,
    agent_route_text,
    attempt_ref,
    latest_pass,
    node_key,
    runner_label,
    wave_lane_heads,
)
from dopflow.notifiers import exported_runs_dir, git_hunks, notify_all, reanchor_findings
from dopflow.protocols import (
    NotifierEvent,
    RoundEnded,
    RoundStarted,
    RunLanded,
    Task,
    UnitEnded,
    VerifyResults,
    Workspace,
)
from dopflow.report import build_report, findings_result, run_summary_note
from dopflow.rulings import signed
from dopflow.schema import TaskEvent


def _comment_attempt(journal: EventJournal, task_id: str) -> dict[str, Any]:
    """`attempt` of a comment on the task itself: the task's latest node attempt in this run, its
    reference without the task (`<run>/<node>#<attempt>`) and its actual runner beside it
    (`attempt.runner`, `attempt.label` = `<ref> · <runner>`). Empty before the task's first node."""
    state = journal.reconstruct()
    for key in reversed(state.node_order):
        rec = state.nodes.get(key)
        if rec is None or rec.task_id != task_id:
            continue
        ref = attempt_ref(journal.run_id, None, rec.step_id, rec.attempt)
        runner = runner_label(rec.harness, rec.actual_model or rec.model)
        return {
            "attempt": {
                "ref": ref,
                "node": rec.step_id,
                "number": rec.attempt,
                "runner": runner or "",
                "label": f"{ref} · {runner}" if runner else ref,
            }
        }
    return {}


def _findings_text(findings: list[Any]) -> str:
    """Findings one per line as `- [severity] file:line body`, for a board comment."""
    lines = []
    for f in findings:
        if not isinstance(f, dict):
            lines.append(f"- {f}")
            continue
        where = f.get("file") or ""
        if where and f.get("line") is not None:
            where += f":{f['line']}"
        head = f"[{f.get('severity', 'medium')}]" + (f" {where}" if where else "")
        lines.append(f"- {head} {f.get('body', '')}".rstrip())
    return "\n".join(lines)


class LandingMixin(EngineHost):
    """What a `StepEngine` writes back: board transitions, comments, notes, the lane's release.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    def _notify(self, journal: EventJournal, event: NotifierEvent) -> None:
        """Hand `event` to every notifier. A notifier that fails is journaled in `journal`; the run
        and the round go on."""

        def failed(notifier: str, kind: str, error: str) -> None:
            journal.append(NotifierFailedEvent(notifier=notifier, notified=kind, error=error))

        with exported_runs_dir(self.runs_dir):
            notify_all(self.notifiers, event, on_failure=failed)

    def _guarded_notify(self, journal: EventJournal, build: Callable[[], list[NotifierEvent]]) -> None:
        """Build the events with `build` and notify each; a failure to build is journaled like a
        failing notifier. Builds nothing when no notifier is installed."""
        if not self.notifiers:
            return
        try:
            events = build()
        except Exception as exc:  # noqa: BLE001 - notifying must not fail the run or the round
            journal.append(NotifierFailedEvent(notifier="dopflow", notified="build", error=str(exc) or type(exc).__name__))
            return
        for event in events:
            self._notify(journal, event)

    def _head_of(self, ws: Workspace) -> str | None:
        head = getattr(self.workspace, "head", None)
        return head(ws) if head is not None and _lane_readable(ws.path) else None

    def _resolved_base(self, ws: Workspace) -> RunBase:
        """The base of a starting run, as `ws`, the first workspace cut from it, resolved it."""
        name = ws.base_name or self.base_ref
        branch_of = getattr(self.workspace, "landing_branch", None)
        branch = branch_of(name) if branch_of is not None else None
        return RunBase(name=name, commit=ws.base_ref, branch=branch, ref=self.base_ref)

    def _journaled_base(self, first: RunStartedEvent | None) -> RunBase | None:
        """The base the run's first start `first` journaled; a `run_started` without `run_base`
        gives it through `base_name` and `base_commit`. None when neither is there."""
        if first is None:
            return None
        if first.run_base is not None:
            return first.run_base
        if first.base_name is None:
            return None
        branch_of = getattr(self.workspace, "landing_branch", None)
        return RunBase(
            name=first.base_name,
            commit=first.base_commit,
            branch=branch_of(first.base_name) if branch_of is not None else None,
        )

    def _base_gone(self, base: RunBase) -> bool:
        """Whether the branch of the base checkout that `base` names no longer exists."""
        branch_of = getattr(self.workspace, "landing_branch", None)
        # `landing_branch` names a local branch itself, so another answer means the branch is gone
        return branch_of is not None and base.branch is not None and branch_of(base.branch) != base.branch

    def _require_landing_target(self, run: LiveRun, nid: str, *, writes: bool) -> None:
        """Park the run before node `nid` of a run that lands into the base checkout when its
        target (`run.landing_base`) cannot be reached: its branch is gone, or `nid` writes the base
        checkout and no checkout has that branch checked out. A node that writes gets the checkout
        that has it as `base.dir`."""
        base = run.landing_base
        branch_of = getattr(self.workspace, "landing_branch", None)
        checkout_of = getattr(self.workspace, "landing_checkout", None)
        if base is None or branch_of is None or checkout_of is None:
            return
        target = base.branch or f"the detached HEAD at {(base.commit or base.name)[:12]}"
        if self._base_gone(base):
            problem = "which no longer exists; restore it and check it out"
        elif not writes:
            return
        else:
            checkout = checkout_of(base.branch)
            if checkout is not None and self._holds_base(run.ws, checkout, base):
                run.ws = run.ws.model_copy(update={"base_dir": checkout})
                return
            on = branch_of("HEAD") or "a detached HEAD"
            problem = f"and the base checkout is on {on}; check out {target}"
        reason = f"node {nid} parked: the run lands on {target}, {problem}, then dop resume continues it"
        run.journal.append(NodeWaitingEvent(node_id=nid, task_id=run.task.id, reason=reason))
        raise _RunParked(reason)

    def _holds_base(self, ws: Workspace, checkout: Path, base: RunBase) -> bool:
        """Whether `checkout` is the run's: a branch names it, a detached HEAD only while it holds
        the commit the run started on."""
        contains = getattr(self.workspace, "contains", None)
        if base.branch is not None or base.commit is None or contains is None:
            return True
        return bool(contains(ws.model_copy(update={"path": checkout}), base.commit))

    def _land_turn(self, run: LiveRun, *, flow_name: str) -> AbstractAsyncContextManager[Hold]:
        """The turn of the unit run `run` to run the land flow `flow_name` on its target branch;
        a wait for it is journaled."""
        return self._holding(
            self._land_lock(run.ws), run, kind="land", name=run.ws.base_name or self.base_ref, node_id=flow_name
        )

    def _land_lock(self, ws: Workspace) -> TrackedLock:
        """Per-target-branch lock serializing concurrent unit `scheduler.land` runs onto the same
        wave/base branch."""
        base_dir = ws.base_dir.resolve() if ws.base_dir is not None else None
        key = (base_dir, ws.base_name or self.base_ref)
        lock = self._land_locks.get(key)
        if lock is None:
            lock = TrackedLock()
            self._land_locks[key] = lock
        return lock

    def _land_tip(self, run: LiveRun) -> str | None:
        """The lane's head when the land flow first started, kept in the run directory so a run
        that resumes inside the land flow (after a rebase moved the lane) still diffs from the
        pre-landing tip; a run that starts fresh overwrites it."""
        kept = run.journal.run_dir / "land-tip"
        try:
            if not run.fresh and kept.is_file():  # a fresh start measures the tip again
                return kept.read_text(encoding="utf-8").strip() or None
            tip = self._head_of(run.ws)
            if tip is not None:
                kept.write_text(tip, encoding="utf-8")
            return tip
        except Exception:  # noqa: BLE001 - re-anchoring is best effort and must not fail the run
            return None

    def _land_reached_base(self, events: list[JournalEvent]) -> bool:
        """Whether the land flow of the run of `events` wrote the base in a start of its latest pass
        so far (`latest_pass`): one of its `base-write` nodes moved the base's HEAD, or all that have to
        run completed. Those are the ones that started, and the ones of the land flow's steps, subflows and `switch` cases, apart
        from what a `when:` decided to skip or a `switch` did not choose."""
        land = self.workflow.scheduler.land
        assert land is not None
        flows = set(self.workflow.flows_of(land))
        completed: dict[str, bool] = {}  # per `base-write` node of the land flow, its latest attempt
        holds: dict[str, bool] = {}  # per step with a `when:`, its latest decision
        chosen: dict[str, str] = {}  # per `switch` step, the flow it chose last
        for ev in latest_pass(events):
            if isinstance(ev, NodeStartedEvent) and ev.access == "base-write" and ev.flow in flows:
                completed[ev.node_id] = False
            elif isinstance(ev, NodeCompletedEvent) and ev.node_id in completed:
                if ev.base_head is not None:
                    return True
                completed[ev.node_id] = True
            elif isinstance(ev, WhenEvaluatedEvent) and ev.edge is None:
                holds[ev.node_id] = ev.holds
            elif isinstance(ev, SwitchTakenEvent):
                chosen[ev.node_id] = ev.target
            elif isinstance(ev, EdgeTakenEvent) and ev.flow in flows:
                for nid in self._steps_run_again(ev):
                    holds.pop(nid, None)
                    chosen.pop(nid, None)
        required: set[str] = set()
        seen = {land}
        walk = [land]
        while walk:
            flow = walk.pop()
            for step in self.workflow.flows[flow]:
                nid = f"{flow}/{step.step_id}"
                if not holds.get(nid, True):
                    continue
                targets: list[str] = []
                if step.type == "subflow" and step.run is not None:
                    targets = [step.run]
                elif step.type == "switch":
                    cases = step.switch_flows()
                    # an edit of the file may have renamed or removed the flow the switch chose
                    targets = [chosen[nid]] if chosen.get(nid) in cases else cases
                elif step.use is not None and self.workflow.modules[step.use].access == "base-write":
                    required.add(nid)
                for target in targets:
                    if target not in seen:
                        seen.add(target)
                        walk.append(target)
        return bool(completed) and all(completed.values()) and required <= completed.keys()

    def _steps_run_again(self, taken: EdgeTakenEvent) -> list[str]:
        """The node ids of the steps that the edge `taken` goes back to: those from the earliest step
        its `goto` or `then` names on, and every step of the flows they run. None for an edge that
        names no step of its flow."""
        steps = self.workflow.flows[taken.flow]
        step = next((s for s in steps if s.step_id == taken.step_id), None)
        edge = None if step is None else (step.on_fail if taken.edge == "on_fail" else step.on_findings)
        ids = [s.step_id for s in steps]
        if edge is None:
            return []
        targets = [ids.index(name) for name in (edge.goto, edge.then) if name is not None and name in ids]
        if not targets:
            return []
        again: list[str] = []
        for later in steps[min(targets) :]:
            again.append(f"{taken.flow}/{later.step_id}")
            for target in ([later.run] if later.type == "subflow" and later.run else later.switch_flows()):
                for flow in self.workflow.flows_of(target):
                    again.extend(f"{flow}/{s.step_id}" for s in self.workflow.flows[flow])
        return again

    def _notify_round_started(self, journal: EventJournal, units: list[str]) -> None:
        self._guarded_notify(journal, lambda: [RoundStarted(round_id=journal.run_id, units=units)])

    def _notify_round_ended(
        self, run: LiveRun, *, ok: bool, landed: bool, error: str | None, units: list[str]
    ) -> None:
        journal = run.journal
        self._guarded_notify(
            journal,
            lambda: [
                RoundEnded(
                    round_id=journal.run_id,
                    ok=ok,
                    landed=landed,
                    error=error,
                    units=units,
                    report=build_report(journal, repo=run.ws.path),
                )
            ],
        )

    def _notify_unit_ended(
        self, journal: EventJournal, repo: Path, *, round_id: str | None, unit_id: str, run_id: str | None,
        status: str, landed: bool, error: str | None,
    ) -> None:
        """Notify `UnitEnded` for a unit whose run journal is `run_id` under the runs directory (or
        `journal` itself when it is that run)."""

        def build() -> list[NotifierEvent]:
            report = None
            if run_id is not None:
                unit_journal = journal if run_id == journal.run_id else EventJournal(self.runs_dir / run_id)
                report = build_report(unit_journal, repo=repo)
            return [
                UnitEnded(
                    round_id=round_id, unit_id=unit_id, run_id=run_id, status=status, landed=landed, error=error,
                    report=report,
                )
            ]

        self._guarded_notify(journal, build)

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
    ) -> None:
        """Notify what a run that ended tells: its verify results; for a run outside a wave also
        its unit end and, when it landed (on its base, or for a unit run on the wave lane), `RunLanded` with the review findings re-anchored to the
        landed commit (`tip` is the lane's head before the land flow)."""
        task, journal, ws = run.task, run.journal, run.ws
        round_id = run.wave.id if run.wave is not None else None

        def build_verify() -> list[NotifierEvent]:
            criteria = [c for c in outputs.get("review.criteria") or [] if isinstance(c, dict)]
            state = journal.reconstruct()
            open_findings = [dict(f) for found in state.open_findings_by_node.values() for f in found]
            return [
                VerifyResults(
                    round_id=round_id,
                    unit_id=task.id,
                    run_id=journal.run_id,
                    ok=ok,
                    criteria=criteria,
                    open_findings=open_findings,
                )
            ]

        def build_end() -> list[NotifierEvent]:
            return [
                UnitEnded(
                    unit_id=task.id,
                    run_id=journal.run_id,
                    status=status,
                    landed=landed and ok,
                    error=error,
                    report=build_report(journal, repo=ws.path),
                )
            ]

        def build_landed() -> list[NotifierEvent]:
            commit = self._head_of(ws)
            findings = [
                f
                for key, value in outputs.items()
                if key.endswith(".findings") and isinstance(value, list)
                for f in value
                if isinstance(f, dict)
            ]
            if tip is not None and commit is not None and tip != commit:
                findings = reanchor_findings(findings, git_hunks(ws.path, tip, commit))
            return [
                RunLanded(round_id=round_id, run_id=journal.run_id, task_id=task.id, commit=commit, findings=findings)
            ]

        # each event is built apart, so a failure in one cannot drop the others
        self._guarded_notify(journal, build_verify)
        if run.wave is None:
            self._guarded_notify(journal, build_end)
        if ok and landed:
            self._guarded_notify(journal, build_landed)

    def _drop_foreign_commits(self, ws: Workspace, unit_id: str, journal: EventJournal) -> str | None:
        """Take the commits of other work off the lane `ws` of a unit run of `unit_id` before its
        first node: a lane kept from an earlier wave holds what that wave's lane held when the lane
        was cut from it or rebased onto it. A commit is foreign when the base lacks it, a wave lane
        of the unit's earlier runs held it, and no landing of the unit itself put it there.

        Returns why the lane cannot be used, naming the commits, or None. A workspace provider
        without `commits_beyond_base` and `drop_commits` is not checked."""
        beyond = getattr(self.workspace, "commits_beyond_base", None)
        drop = getattr(self.workspace, "drop_commits", None)
        if beyond is None or drop is None:
            return None
        foreign: list[str] = []
        try:
            lane: list[str] = beyond(ws, "HEAD")
            if not lane:
                return None
            others, own = wave_lane_heads(self.runs_dir, unit_id, exclude_run=journal.run_id)
            held = {head: set(beyond(ws, head)) for head in others}
            found = set[str]().union(*held.values()).intersection(lane)
            for landing in own:
                # what the landing added to the wave lane: not what a head held that it does not build on
                before = set[str]().union(*(h for h in held.values() if landing not in h))
                found -= set(beyond(ws, landing)) - before
            foreign = [c for c in lane if c in found]
            if not foreign:
                return None
            refs = drop(ws, foreign, f"{journal.run_id}-{ws.lane}")
        except Exception as exc:  # noqa: BLE001 - a lane that cannot be cleaned fails its unit, not the wave
            named = f": {', '.join(c[:12] for c in foreign)}" if foreign else ""
            return (
                f"lane '{ws.lane}' may carry commits of other work that its base lacks{named}; "
                f"they cannot be left out ({exc}). Take them off the lane in {ws.path} by hand, "
                "then set its task ready again"
            )
        journal.append(LaneCommitsLeftOutEvent(lane=ws.lane, commits=foreign, refs=refs))
        return None

    def _replayed_commit(self, ws: Workspace, journal: EventJournal, commit: str) -> bool:
        """Whether `commit` was on the lane before this run left commits of other work out of it
        and is none of those: its change is on the lane still, under another commit."""
        beyond = getattr(self.workspace, "commits_beyond_base", None)
        if beyond is None:
            return False
        return any(
            commit not in ev.commits and any(commit in beyond(ws, ref) for ref in ev.refs)
            for ev in journal.read_events()
            if isinstance(ev, LaneCommitsLeftOutEvent)
        )

    def _warn_landed_dirty(self, run: LiveRun) -> None:
        """Journal `landed_dirty` when the landed lane holds uncommitted changes, read through the
        workspace provider's optional `dirty`; a provider that cannot tell journals nothing."""
        dirty = getattr(self.workspace, "dirty", None)
        if dirty is None:
            return
        try:
            if not dirty(run.ws):
                return
        except Exception:  # noqa: BLE001 - a warning that cannot be read must not undo a landing
            return
        run.journal.append(
            LandedDirtyEvent(
                task_id=run.task.id,
                lane=run.ws.lane,
                path=str(run.ws.path),
                base=run.ws.base_name or self.base_ref,
            )
        )

    def _release_lane(
        self, task: Task, ws: Workspace, journal: EventJournal, *, ok: bool, landed: bool, parked: bool = False
    ) -> None:
        """Give a landed lane back through the workspace provider, after the last board transition
        and snapshot that need it, and journal `lane_release`; a lane that stays journals why."""
        if self.workspace is None:
            return
        if parked:
            kept = "the task parked"
        elif not ok:
            kept = "the run failed"
        elif not landed:
            kept = (
                "the workflow has no scheduler.land"
                if self.workflow.scheduler.land is None
                else "the run did not land (--no-land)"
            )
        elif not self.workflow.scheduler.release_landed:
            kept = "scheduler.release_landed is false"
        elif (release := getattr(self.workspace, "release", None)) is None:
            kept = f"the {self.workspace.name} workspace provider keeps its lanes"
        else:
            try:
                result = release(ws)
                journal.append(
                    LaneReleaseEvent(task_id=task.id, lane=ws.lane, released=result.released, reason=result.reason)
                )
            except Exception as exc:  # noqa: BLE001 - a lane that stays must not undo an ok run
                journal.append(
                    LaneReleaseEvent(task_id=task.id, lane=ws.lane, released=False, reason=f"release failed: {exc}")
                )
            return
        journal.append(LaneReleaseEvent(task_id=task.id, lane=ws.lane, released=False, reason=kept))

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
    ) -> None:
        """Write the `tasks.transitions` entry of `event` through the task provider: status (with
        `note` and `owner`), labels, then the rendered comment, and journal a `board_transition`
        event with the outcome. A failing write is journaled, then re-raised. No entry: nothing is
        written or journaled.

        With `replay` the write makes up for one an ended run owes: what the run or the board shows as
        written is left out, and a task the board moved since gets nothing (`superseded`)."""
        transition = self.workflow.tasks.transitions.for_event(event)
        if transition is None or self.tasks is None:
            return
        record = BoardTransitionEvent(
            task_id=task.id,
            task_event=event,
            status=transition.to,
            labels_added=list(transition.labels.add),
            labels_removed=list(transition.labels.remove),
            owed_from=replay.owed_from if replay is not None else None,
        )
        done: set[str] = set(replay.applied) if replay is not None else set()
        if replay is not None and "status" not in done:
            last = replay.last_status
            if task.status == transition.to and last != transition.to:
                done |= {"status", "comment"}  # the status is on the board: its note and comment went with it
            elif last is not None and task.status not in (last, transition.to):
                journal.append(
                    record.model_copy(
                        update={
                            "ok": False,
                            "superseded": True,
                            "error": f"not written: the board shows {task.status}, dopflow left it {last}",
                        }
                    )
                )
                return
        try:
            with self._board_lock:
                if "status" not in done:
                    # the note quotes gate output and session text: none of it may read as a ruling
                    quoting = signed(note, journal.run_id, first=False) if note else note
                    self.tasks.set_status(task.id, transition.to, note=quoting, owner=owner)
                    done.add("status")
                if (transition.labels.add or transition.labels.remove) and "labels" not in done:
                    self.tasks.edit_labels(task.id, transition.labels.add, transition.labels.remove)
                    done.add("labels")
                if transition.comment and "comment" not in done:
                    body = render_template(
                        transition.comment,
                        {
                            **ctx,
                            **_comment_attempt(journal, task.id),
                            "transition": {
                                "event": event,
                                "reason": reason,
                                "kind": kind,
                                "findings": _findings_text(findings or []),
                            },
                        },
                    )
                    self.tasks.add_comment(task.id, body)
        except Exception as exc:
            journal.append(
                record.model_copy(
                    update={"ok": False, "error": str(exc) or type(exc).__name__, "applied": sorted(done)}
                )
            )
            raise
        journal.append(record)

    def _post_residual_note(self, task: Task, journal: EventJournal) -> None:
        """Post one board note listing the findings no loop acted on, once per task: the journal
        records the post, so a resumed run does not repeat it. A provider without `can_comment`
        posts nothing."""
        if self.tasks is None or "can_comment" not in self.tasks.capabilities:
            return
        state = journal.reconstruct()
        if task.id in state.residual_note_tasks or "" in state.residual_note_tasks:
            return
        # a node key carries its task, so a unit of several tasks posts one note per pass
        findings = [f for key, found in state.residual_by_node.items() if key.startswith(f"{task.id}::") for f in found]
        if not findings:
            return
        body = (
            f"dopflow run {journal.run_id}: {len(findings)} findings no review loop acted on "
            f"(below the loop threshold, or still open when the loop ended):\n\n{_findings_text(findings)}"
        )
        with self._board_lock:
            self.tasks.add_comment(task.id, body)
        journal.append(ResidualNotePostedEvent(task_id=task.id, count=len(findings)))

    def _post_attempt_comment(
        self,
        run: LiveRun,
        *,
        step_id: str,
        module_name: str,
        nid: str,
        attempt: int,
        attempt_outputs: dict[str, Any],
    ) -> None:
        """Post the `tasks.comments` comment of this attempt of step `step_id` (module `module_name`;
        an entry naming either matches) through the task
        provider and journal it: headed as a step comment, with run id, attempt and the
        harness, model, effort and account the attempt ran with. Nothing
        happens without a matching entry, through a provider without `can_comment`, in a wave run, for an empty
        rendering, or when the journal holds the comment already. A failing write is journaled and
        leaves the node's outcome alone."""
        templates = [c.template for c in self.workflow.tasks.comments if c.node in (step_id, module_name)]
        if not templates or self.tasks is None or "can_comment" not in self.tasks.capabilities or run.is_wave_run:
            return
        task, journal = run.task, run.journal
        if f"{node_key(nid, task.id)}#{attempt}" in journal.reconstruct().attempt_comments:
            return
        base = self._context(
            task, fresh=run.fresh, outputs=run.outputs, journal=journal, ws=run.ws, attempt=(step_id, attempt)
        )
        ref = base["attempt"]["ref"]
        base["attempt"] = {**base["attempt"], "result": findings_result(attempt_outputs), "audit": f"dop audit {ref}"}
        ctx = {**base, "output": _nested(attempt_outputs)}
        texts = [t for t in (render_template(tpl, ctx).strip() for tpl in templates) if t]
        if not texts:
            return
        quoted = "\n".join(f"> {line}" if line else ">" for line in "\n\n".join(texts).splitlines())
        # the route of the attempt's latest start: a resume may have switched it
        start = next(
            (
                ev
                for ev in reversed(journal.read_events())
                if isinstance(ev, NodeStartedEvent)
                and (ev.node_id, ev.task_id, ev.attempt) == (nid, task.id, attempt)
            ),
            None,
        )
        route = agent_route_text(start.harness, start.model, start.effort, start.account) if start else None
        head = f"dopflow run {journal.run_id} · {step_id} attempt {attempt}" + (f" · {route}" if route else "")
        body = f"{head} · step comment:\n\n{quoted}\n\nFull output: `dop audit {ctx['attempt']['ref']}`"
        record = AttemptCommentEvent(task_id=task.id, node_id=nid, attempt=attempt)
        try:
            with self._board_lock:
                self.tasks.add_comment(task.id, body)
        except Exception as exc:  # noqa: BLE001 - best effort: a board comment must not fail the node
            record = record.model_copy(update={"ok": False, "error": str(exc) or type(exc).__name__})
        journal.append(record)

    def _post_run_summary(self, task: Task, journal: EventJournal, repo: Path) -> None:
        """Post one note summarizing the run, built from the data `dop report` reads, when
        `tasks.comments` is configured and the provider declares `can_comment`; once per run: the
        journal records the post. A failing write is journaled and leaves the run's outcome alone."""
        if self.tasks is None or not self.workflow.tasks.comments or "can_comment" not in self.tasks.capabilities:
            return
        if journal.reconstruct().run_summary_posted:
            return
        record = RunSummaryNoteEvent(task_id=task.id)
        try:
            summary_body = run_summary_note(build_report(journal, repo=repo), task.id)
            with self._board_lock:
                self.tasks.add_comment(task.id, summary_body)
        except Exception as exc:  # noqa: BLE001 - best effort: the board note must not change the run's outcome
            record = record.model_copy(update={"ok": False, "error": str(exc) or type(exc).__name__})
        journal.append(record)
