"""The exceptions that end a run early: a refused intake, a failed flow, a parked run or task."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from dopflow.outputs import PARK_KEY
from dopflow.protocols import TaskPark

if TYPE_CHECKING:
    from dopflow.journal import ConfigChange


def _raise_if_parked(node_outputs: dict[str, Any], node_id: str) -> None:
    """End the run as parked when the node delivered `task.park`, whether it succeeded or failed:
    a declared park is the node's answer, and no edge retries it."""
    park = node_outputs.get(PARK_KEY)
    if park is not None:
        raise _TaskParked(TaskPark.model_validate(park), node_id)


class IntakeRefused(RuntimeError):
    """A fresh run of a task the intake rules do not admit; raised before a lane is acquired."""


class ResumeConfigChanged(RuntimeError):
    """A resumed run differs from the interrupted run's configuration under `resume.on_change: stop`."""

    def __init__(self, run_id: str, changes: list[ConfigChange], *, command: str) -> None:
        self.run_id = run_id
        self.changes = list(changes)
        self.command = command
        details = "; ".join(c.format() for c in self.changes)
        super().__init__(
            f"cannot resume run {run_id}: configuration changed ({details}); accept with: {command}"
        )


class _RunParked(Exception):
    """A node parked on an account limit: the run ends interrupted and `dop resume` continues it.

    `account` is the account the node waits for, `until` the epoch second it frees up."""

    def __init__(self, message: str, *, account: str | None = None, until: int | None = None) -> None:
        super().__init__(message)
        self.account = account
        self.until = until


class _TaskParked(Exception):
    """A node delivered `task.park`: the run ends with the task event `parked`."""

    def __init__(self, park: TaskPark, node_id: str) -> None:
        super().__init__(f"node {node_id} parked the task ({park.kind}): {park.reason}")
        self.park = park


class _FlowFailure(Exception):
    """A failed flow; `exhausted` when a bounded loop ran out, with the loop's open `findings`."""

    def __init__(self, message: str, *, exhausted: bool = False, findings: list[Any] | None = None) -> None:
        super().__init__(message)
        self.exhausted = exhausted
        self.findings = findings or []
