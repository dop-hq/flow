"""`dopflow.task_providers` socket: `example-json` keeps the task board in a JSON file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from dopflow.plugin import CanonicalStatus, Task

if TYPE_CHECKING:
    from dopflow.plugin import TaskProviderWorkflow


class JsonTaskProvider:
    """A board in `tasks.json`: `{"tasks": [{"id": ..., "title": ..., "status": "ready"}, ...]}`.

    The file holds canonical statuses, so the provider needs no `StatusRule`. `capabilities` names
    the optional methods it has: `can_sync` for `sync`. It has no `create_task` or `check_criteria`,
    so dopflow never calls them.
    """

    name = "example-json"
    contract_version = "4.18"  # dopflow.plugin contract this provider is built against
    capabilities: ClassVar[set[str]] = {"can_sync"}

    def __init__(self, path: Path) -> None:
        self.path = path
        self._tasks = self._load()

    @classmethod
    def from_workflow(
        cls, wf: TaskProviderWorkflow, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> JsonTaskProvider | None:
        """`tasks_path` when given, else `tasks.json` beside the workflow; dopflow calls this to build the provider."""
        return cls(tasks_path or workflow_path.parent / "tasks.json")

    def _load(self) -> list[Task]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return [Task.model_validate(item) for item in raw.get("tasks", [])]

    def _write(self) -> None:
        payload = {"tasks": [t.model_dump(mode="json") for t in self._tasks]}
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def sync(self) -> None:
        """Read the file again, so changes made outside this process show."""
        self._tasks = self._load()

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        q = query or {}
        out = list(self._tasks)
        if status := q.get("status"):
            out = [t for t in out if t.status == status]
        if label := q.get("label"):
            out = [t for t in out if label in t.labels]
        return out

    def get_task(self, task_id: str) -> Task:
        for task in self._tasks:
            if task.id == task_id:
                return task
        raise KeyError(f"Task not found: {task_id}")

    def claim(self, task_id: str, owner: str) -> bool:
        task = self.get_task(task_id)
        if task.status != "ready":
            return False
        task.status = "in_progress"
        task.meta["owner"] = owner
        self._write()
        return True

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        task = self.get_task(task_id)
        task.status = status
        if note:
            task.meta.setdefault("notes", []).append(note)
        if owner:
            task.meta["owner"] = owner
        self._write()

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        task = self.get_task(task_id)
        task.labels = [lab for lab in task.labels if lab not in remove]
        task.labels += [lab for lab in add if lab not in task.labels]
        self._write()

    def add_comment(self, task_id: str, body: str) -> None:
        self.get_task(task_id).meta.setdefault("comments", []).append(body)
        self._write()
