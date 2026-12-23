"""Local YAML TaskProvider for 2-minute OSS quickstart and deterministic tests."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import yaml

from dopflow.plugin import CanonicalStatus, CreatedTask, Task, TaskSpec

if TYPE_CHECKING:
    from dopflow.plugin import TaskProviderWorkflow


class YamlTaskProvider:
    """File-backed TaskProvider reading/writing a simple `tasks.yaml` list."""

    name = "yaml"
    contract_version = "4.3"  # dopflow.plugin contract this adapter is built against
    capabilities: ClassVar[set[str]] = {"can_create", "can_sync"}

    def __init__(self, path: Path) -> None:
        self.path = path
        self._tasks: list[Task] = self._load()

    @classmethod
    def from_workflow(
        cls, wf: TaskProviderWorkflow, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> YamlTaskProvider | None:
        """The first `tasks.yaml` that exists of `tasks_path`, the one beside the workflow and the
        one in `repo`; else `tasks_path` as a new file, or None without it."""
        for cand in (tasks_path, workflow_path.parent / "tasks.yaml", repo / "tasks.yaml"):
            if cand is not None and cand.is_file():
                return cls(cand)
        return cls(tasks_path) if tasks_path is not None else None

    def _load(self) -> list[Task]:
        if not self.path.exists():
            return []
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        items = raw.get("tasks", []) if isinstance(raw, dict) else raw
        return [Task.model_validate(_with_dod(item)) for item in items]

    def sync(self) -> None:
        """Read the file again, so changes made outside this process show."""
        self._tasks = self._load()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"tasks": [t.model_dump(mode="json") for t in self._tasks]}
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        tmp.replace(self.path)

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        q = query or {}
        out = list(self._tasks)
        if status := q.get("status"):
            out = [t for t in out if t.status == status]
        if label := q.get("label"):
            out = [t for t in out if label in t.labels]
        return out

    def get_task(self, task_id: str) -> Task:
        for t in self._tasks:
            if t.id == task_id:
                return t
        raise KeyError(f"Task not found: {task_id}")

    def _task_to_write(self, task_id: str) -> Task:
        """The task as the file holds it now: a write keeps what others changed since the last read."""
        self.sync()
        return self.get_task(task_id)

    def claim(self, task_id: str, owner: str) -> bool:
        t = self._task_to_write(task_id)
        if t.status != "ready":
            return False
        t.status = "in_progress"
        t.meta["owner"] = owner
        self._write()
        return True

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        t = self._task_to_write(task_id)
        t.status = status
        if note:
            t.meta.setdefault("notes", []).append(note)
        if owner:
            t.meta["owner"] = owner
        self._write()

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        t = self._task_to_write(task_id)
        t.labels = [lab for lab in t.labels if lab not in remove]
        t.labels += [lab for lab in add if lab not in t.labels]
        self._write()

    def add_comment(self, task_id: str, body: str) -> None:
        t = self._task_to_write(task_id)
        t.meta.setdefault("comments", []).append(body)
        self._write()

    def append_note(self, task_id: str, body: str) -> None:
        """Append `body` to the task's notes without altering its status or labels."""
        t = self._task_to_write(task_id)
        t.meta.setdefault("notes", []).append(body)
        self._write()

    def record_run(self, task_id: str, run_id: str) -> None:
        """Record `run_id` in the task's `runs` list (deduplicated, preserving order) and sync."""
        t = self._task_to_write(task_id)
        if run_id not in t.runs:
            t.runs.append(run_id)
            self._write()

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        """Append a task built from `spec` under the next free `TASK-<n>` ID; labels all stay."""
        self.sync()
        task = Task(
            id=self._next_id(),
            title=spec.title,
            description=spec.description,
            status=spec.status,
            kind=spec.kind,
            tier=spec.tier,
            parent_id=spec.parent_id,
            dependencies=[str(dep) for dep in spec.dependencies],
            labels=list(dict.fromkeys(spec.labels)),
            criteria=list(spec.criteria),  # type: ignore[arg-type]  # numbered by Task's validator
        )
        self._tasks.append(task)
        self._write()
        return CreatedTask(task=task)

    def _next_id(self) -> str:
        """`TASK-<n>`, `n` one above the highest number of a `TASK-<n>` ID in the file."""
        numbers = [int(m.group(1)) for t in self._tasks if (m := _TASK_NUMBER.fullmatch(t.id))]
        return f"TASK-{max(numbers, default=0) + 1}"


_TASK_NUMBER = re.compile(r"TASK-(\d+)", re.IGNORECASE)


def _with_dod(item: Any) -> Any:
    """`item` with a `meta.definition_of_done` list moved to `dod` when it has no `dod` of its own."""
    if not isinstance(item, dict) or "dod" in item:
        return item
    meta = item.get("meta")
    if not isinstance(meta, dict) or "definition_of_done" not in meta:
        return item
    rest = {k: v for k, v in meta.items() if k != "definition_of_done"}
    return {**item, "dod": meta["definition_of_done"], "meta": rest}
