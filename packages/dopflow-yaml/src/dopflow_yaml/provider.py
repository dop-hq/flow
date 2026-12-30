"""Local YAML TaskProvider for 2-minute OSS quickstart and deterministic tests."""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

import yaml

from dopflow.plugin import CanonicalStatus, CreatedTask, DoneTasks, Task, TaskSpec

if TYPE_CHECKING:
    from dopflow.plugin import TaskProviderWorkflow


_FAST_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _load_yaml(text: str) -> Any:
    """`yaml.safe_load`, through libyaml where PyYAML has it: a large board stays quick to read."""
    try:
        return yaml.load(text, Loader=_FAST_LOADER)
    except yaml.YAMLError:
        return yaml.safe_load(text)  # the pure parser decides, and words the error


class YamlTaskProvider:
    """File-backed TaskProvider reading/writing a simple `tasks.yaml` list."""

    name = "yaml"
    contract_version = "4.14"  # dopflow.plugin contract this adapter is built against
    capabilities: ClassVar[set[str]] = {"can_create", "can_sync"}

    def __init__(self, path: Path) -> None:
        self.path = path
        self._tasks: list[Task] = self._load()

    @classmethod
    def from_workflow(
        cls, wf: TaskProviderWorkflow, *, workflow_path: Path, tasks_path: Path | None, repo: Path
    ) -> YamlTaskProvider | None:
        """The file at `tasks_path`, else the first `tasks.yaml` that exists beside the workflow or
        in `repo`. A missing `tasks_path` raises FileNotFoundError; no `tasks.yaml` gives None."""
        if tasks_path is not None:
            if not tasks_path.is_file():
                raise FileNotFoundError(f"No tasks file at {tasks_path}")
            return cls(tasks_path)
        for cand in (workflow_path.parent / "tasks.yaml", repo / "tasks.yaml"):
            if cand.is_file():
                return cls(cand)
        return None

    def _read(self) -> Any:
        """The document the file holds, `{}` for a missing or empty one."""
        if not self.path.exists():
            return {}
        return _load_yaml(self.path.read_text(encoding="utf-8")) or {}

    def _load(self) -> list[Task]:
        return [_task(item) for item in _items(self._read())]

    def sync(self) -> None:
        """Read the file again, so changes made outside this process show."""
        self._tasks = self._load()

    @contextlib.contextmanager
    def _editing(self) -> Iterator[list[Any]]:
        """The task items as the file holds them now, to be changed in place. A change is written
        back with everything else of the document, and no other writer gets in between."""
        target = self.path.resolve()  # a symlink stays one: its target is what changes
        target.parent.mkdir(parents=True, exist_ok=True)
        # The lock is on the directory: the file is replaced by each write, the directory stays.
        lock = os.open(target.parent, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released when the descriptor closes
            document = self._read()
            items = _items(document)
            before = _dump(items)
            yield items
            tasks = [_task(item) for item in items]
            if _dump(items) != before:
                if isinstance(document, dict):
                    document["tasks"] = items
                _replace(target, _dump(document if isinstance(document, dict) else items))
            self._tasks = tasks
        finally:
            os.close(lock)

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        q = query or {}
        out = list(self._tasks)
        if status := q.get("status"):
            out = [t for t in out if t.status == status]
        if label := q.get("label"):
            out = [t for t in out if label in t.labels]
        return out

    def list_done_tasks(self) -> DoneTasks:
        """None: the file holds every task, done ones included."""
        return DoneTasks()

    def get_task(self, task_id: str) -> Task:
        for t in self._tasks:
            if t.id == task_id:
                return t
        raise KeyError(f"Task not found: {task_id}")

    def claim(self, task_id: str, owner: str) -> bool:
        with self._editing() as items:
            item = _item(items, task_id)
            if _task(item).status != "ready":
                return False
            item["status"] = "in_progress"
            _set_meta(item, "owner", owner)
        return True

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        with self._editing() as items:
            item = _item(items, task_id)
            item["status"] = status
            if note:
                _append_meta(item, "notes", note)
            if owner:
                _set_meta(item, "owner", owner)

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        with self._editing() as items:
            item = _item(items, task_id)
            old = _task(item).labels
            labels = [lab for lab in old if lab not in remove]
            labels += [lab for lab in add if lab not in labels]
            if labels != old:
                item["labels"] = labels

    def add_comment(self, task_id: str, body: str) -> None:
        with self._editing() as items:
            _append_meta(_item(items, task_id), "comments", body)

    def append_note(self, task_id: str, body: str) -> None:
        """Append `body` to the task's notes without altering its status or labels."""
        with self._editing() as items:
            _append_meta(_item(items, task_id), "notes", body)

    def record_run(self, task_id: str, run_id: str) -> None:
        """Record `run_id` in the task's `runs` list (deduplicated, preserving order) and sync."""
        with self._editing() as items:
            item = _item(items, task_id)
            runs = _task(item).runs
            if run_id not in runs:
                item["runs"] = [*runs, run_id]

    def create_task(self, spec: TaskSpec) -> CreatedTask:
        """Append a task built from `spec` under the next free `TASK-<n>` ID; labels all stay."""
        with self._editing() as items:
            task = Task(
                id=_next_id([_task(item) for item in items]),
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
            items.append(task.model_dump(mode="json"))
        return CreatedTask(task=task)


_TASK_NUMBER = re.compile(r"TASK-(\d+)", re.IGNORECASE)


def _next_id(tasks: list[Task]) -> str:
    """`TASK-<n>`, `n` one above the highest number of a `TASK-<n>` ID among `tasks`."""
    numbers = [int(m.group(1)) for t in tasks if (m := _TASK_NUMBER.fullmatch(t.id))]
    return f"TASK-{max(numbers, default=0) + 1}"


def _items(document: Any) -> list[Any]:
    """The task items of `document`: its `tasks` list, or the document itself when it is a list."""
    return (document.get("tasks") or []) if isinstance(document, dict) else document


def _task(item: Any) -> Task:
    return Task.model_validate(_with_dod(item))


def _item(items: list[Any], task_id: str) -> dict[str, Any]:
    for item in items:
        if _task(item).id == task_id:
            return cast("dict[str, Any]", item)
    raise KeyError(f"Task not found: {task_id}")


# A YAML alias shares one object between tasks, so a changed value is a new object.
def _set_meta(item: dict[str, Any], key: str, value: Any) -> None:
    item["meta"] = {**item.get("meta", {}), key: value}


def _append_meta(item: dict[str, Any], key: str, value: str) -> None:
    """Add `value` to the list `meta[key]`; a string there is its first entry."""
    old = item.get("meta", {}).get(key) or []
    _set_meta(item, key, [*([old] if isinstance(old, str) else old), value])


class _Dumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, text: str) -> yaml.ScalarNode:
    # Unescaped, U+0085 reads back as a line break; a double-quoted scalar escapes it.
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style='"' if "\x85" in text else None)


_Dumper.add_representer(str, _represent_str)


def _dump(document: Any) -> str:
    return yaml.dump(document, Dumper=_Dumper, sort_keys=False, allow_unicode=True)


def _replace(target: Path, text: str) -> None:
    """Put `text` in place of `target` in one step, through a temporary file of this write's own."""
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with open(fd, "w", encoding="utf-8") as tmp:
            os.fchmod(tmp.fileno(), mode)
            tmp.write(text)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def _with_dod(item: Any) -> Any:
    """`item` with a `meta.definition_of_done` list moved to `dod` when it has no `dod` of its own."""
    if not isinstance(item, dict) or "dod" in item:
        return item
    meta = item.get("meta")
    if not isinstance(meta, dict) or "definition_of_done" not in meta:
        return item
    rest = {k: v for k, v in meta.items() if k != "definition_of_done"}
    return {**item, "dod": meta["definition_of_done"], "meta": rest}
