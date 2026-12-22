"""The `file-tasks` control step: a node's task drafts become board tasks through the task provider."""

from __future__ import annotations

import time
from typing import Any

from dopflow.board import BoardError, create_board_task
from dopflow.engine.context import render_template
from dopflow.engine.errors import _FlowFailure
from dopflow.engine.host import EngineHost
from dopflow.engine.nodes import _deliver
from dopflow.engine.run_state import LiveRun
from dopflow.journal import (
    NodeCompletedEvent,
    NodeFailedEvent,
    NodeStartedEvent,
    TaskCreatedEvent,
    node_key,
)
from dopflow.outputs import OutputError, validate_drafts
from dopflow.protocols import TaskSpec
from dopflow.schema import StepSpec

FILE_TASKS = "file-tasks"


class _DraftsFailed(Exception):
    """The step cannot create its drafts; the flow fails with this message."""


class FileTasksMixin(EngineHost):
    """How a `StepEngine` runs a `file-tasks` step.

    The step journals `node_started`, one `task_created` per created task and `node_completed` with
    its `into:` output, under the node id `<flow>/<step id>`. A resume replays a completed execution
    and continues an interrupted one, skipping each draft a `task_created` names.

    A mixin of `StepEngine`: it reads the engine's attributes and calls its other methods."""

    async def _file_tasks(self, run: LiveRun, *, flow_name: str, step: StepSpec) -> None:
        assert step.from_ is not None and step.into is not None
        nid = f"{flow_name}/{step.step_id}"
        task, journal = run.task, run.journal
        nkey = node_key(nid, task.id)
        attempt, rec = run.next_execution(nkey)

        created: dict[int, str] = {}
        if rec is not None:
            if rec.terminal == "completed":
                _deliver(run.outputs, rec.outputs, [])
                return
            if rec.terminal == "failed":
                raise _FlowFailure(rec.error or f"node {nid} failed")
            created = dict(rec.created)

        journal.append(
            NodeStartedEvent(
                node_id=nid,
                flow=flow_name,
                step_id=step.step_id,
                node_type=FILE_TASKS,
                task_id=task.id,
                attempt=attempt,
                **self._workspace_state(run.ws),
            )
        )
        t0 = time.monotonic()
        try:
            ids = self._create_drafts(run, step=step, nid=nid, attempt=attempt, created=created)
        except _DraftsFailed as exc:
            error = f"node {nid}: {exc}"
            journal.append(
                NodeFailedEvent(
                    node_id=nid, task_id=task.id, error=error, duration_ms=int((time.monotonic() - t0) * 1000)
                )
            )
            raise _FlowFailure(error) from None
        outputs = {step.into: ids}
        journal.append(
            NodeCompletedEvent(
                node_id=nid, task_id=task.id, outputs=outputs, duration_ms=int((time.monotonic() - t0) * 1000)
            )
        )
        _deliver(run.outputs, outputs, [])

    def _create_drafts(
        self, run: LiveRun, *, step: StepSpec, nid: str, attempt: int, created: dict[int, str]
    ) -> list[str]:
        """Create every draft of `step.from_` not in `created` (draft index -> task ID, from the
        journal), in draft order, and return the task IDs of all drafts."""
        key = step.from_ or ""
        if key not in run.outputs:
            raise _DraftsFailed(f"from: '{key}' has not been produced by any node")
        try:
            drafts = [TaskSpec.model_validate(d) for d in validate_drafts(key, run.outputs[key])]
        except OutputError as exc:
            raise _DraftsFailed(str(exc)) from None
        if not drafts:
            return []
        if self.tasks is None:
            raise _DraftsFailed("no task provider to create the drafts on")
        if "can_create" not in self.tasks.capabilities:
            raise _DraftsFailed(f"task provider '{self.tasks.name}' cannot create tasks (no can_create)")
        ctx: dict[str, Any] = self._context(
            run.task, fresh=run.fresh, outputs=run.outputs, journal=run.journal, ws=run.ws
        )
        extra = [label for label in (render_template(t, ctx).strip() for t in step.labels or []) if label]
        ids: list[str] = []
        for index, draft in enumerate(drafts):
            if index in created:
                ids.append(created[index])
                continue
            spec = draft.model_copy(
                update={
                    "labels": list(dict.fromkeys([*draft.labels, *extra])),
                    "dependencies": [ids[d] if isinstance(d, int) else d for d in draft.dependencies],
                }
            )
            try:
                result = create_board_task(self.tasks, spec, lock=self._board_lock)
            except BoardError as exc:
                raise _DraftsFailed(f"creating draft {index} ('{draft.title}') failed: {exc}") from None
            run.journal.append(
                TaskCreatedEvent(
                    node_id=nid,
                    task_id=run.task.id,
                    attempt=attempt,
                    index=index,
                    created=result.task.id,
                    labels_dropped=list(result.labels_dropped),
                )
            )
            ids.append(result.task.id)
        return ids
