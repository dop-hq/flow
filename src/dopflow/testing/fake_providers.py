"""Fake `TaskProvider`, `WorkspaceProvider` and `StatusRule` for tests of the core and of
packages that build on dopflow. Importing this module needs no test framework."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dopflow.plugin import (
    CONTRACT_VERSION,
    CanonicalStatus,
    CreatedTask,
    LaneRelease,
    Task,
    TaskSpec,
    Workspace,
)

_TASK_NUMBER = re.compile(r"TASK-(\d+)", re.IGNORECASE)
_DEFAULT_CAPABILITIES = frozenset({"can_create", "can_sync", "can_comment", "can_claim", "can_check_criteria"})


class FakeStatusRule:
    """Minimal `StatusRule` for tests: maps board statuses through `status_map` (case-insensitive)
    plus an optional `blocked_label`. With `override` set, always returns `override`. Records every
    call in `calls`."""

    def __init__(
        self, *, blocked_label: str | None = None, override: CanonicalStatus | None = None
    ) -> None:
        self.blocked_label = blocked_label
        self.override = override
        self.calls: list[tuple[str, list[str], dict[str, Any]]] = []

    def canonical_status(
        self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str | Sequence[str]]
    ) -> CanonicalStatus:
        self.calls.append((board_status, list(labels), dict(status_map)))
        if self.override is not None:
            return self.override
        reverse = {
            board.lower(): canonical
            for canonical, boards in status_map.items()
            for board in ([boards] if isinstance(boards, str) else boards)
        }
        status: CanonicalStatus = reverse.get(board_status.lower(), "todo")  # type: ignore[assignment]
        if self.blocked_label and status != "done" and self.blocked_label in labels:
            return "blocked"
        return status


class FakeTaskProvider:
    """In-memory `TaskProvider` for core tests and packages that build on dopflow."""

    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        tasks: Sequence[Task | Mapping[str, Any]] = (),
        *,
        name: str = "fake",
        capabilities: Sequence[str] | set[str] | frozenset[str] | None = None,
    ) -> None:
        self.name = name
        self.capabilities: set[str] = (
            set(_DEFAULT_CAPABILITIES) if capabilities is None else set(capabilities)
        )
        self._tasks: list[Task] = [
            t.model_copy(deep=True) if isinstance(t, Task) else Task.model_validate(dict(t))
            for t in tasks
        ]
        self.comments: list[tuple[str, str]] = []
        self.notes: list[tuple[str, str]] = []
        self.checked_criteria: list[tuple[str, list[int], list[int]]] = []
        self.status_updates: list[tuple[str, CanonicalStatus, str | None, str | None]] = []
        self.label_edits: list[tuple[str, list[str], list[str]]] = []
        self.created: list[CreatedTask] = []
        self.recorded_runs: list[tuple[str, str]] = []
        self.sync_count = 0

    def list_tasks(self, query: dict[str, Any] | None = None) -> list[Task]:
        q = query or {}
        out = list(self._tasks)
        if status := q.get("status"):
            out = [t for t in out if t.status == status]
        if label := q.get("label"):
            out = [t for t in out if label in t.labels]
        if kind := q.get("kind"):
            out = [t for t in out if t.kind == kind]
        if milestone := q.get("milestone"):
            out = [t for t in out if t.meta.get("milestone") == milestone]
        return out

    def get_task(self, task_id: str) -> Task:
        for t in self._tasks:
            if t.id == task_id:
                return t
        raise KeyError(f"Task not found: {task_id}")

    def claim(self, task_id: str, owner: str) -> bool:
        t = self.get_task(task_id)
        if t.status != "ready":
            return False
        t.status = "in_progress"
        t.meta["owner"] = owner
        return True

    def set_status(
        self, task_id: str, status: CanonicalStatus, note: str | None = None, owner: str | None = None
    ) -> None:
        t = self.get_task(task_id)
        t.status = status
        if note:
            t.meta.setdefault("notes", []).append(note)
        if owner:
            t.meta["owner"] = owner
        self.status_updates.append((task_id, status, note, owner))

    def edit_labels(self, task_id: str, add: list[str], remove: list[str]) -> None:
        t = self.get_task(task_id)
        t.labels = [lab for lab in t.labels if lab not in remove]
        t.labels += [lab for lab in add if lab not in t.labels]
        self.label_edits.append((task_id, list(add), list(remove)))

    def add_comment(self, task_id: str, body: str) -> None:
        t = self.get_task(task_id)
        t.meta.setdefault("comments", []).append(body)
        self.comments.append((task_id, body))

    def append_note(self, task_id: str, body: str) -> None:
        """Append `body` to the task's notes without altering its status or labels."""
        t = self.get_task(task_id)
        t.meta.setdefault("notes", []).append(body)
        self.notes.append((task_id, body))

    def record_run(self, task_id: str, run_id: str) -> None:
        """Record `run_id` in the task's `runs` list (deduplicated, preserving order)."""
        t = self.get_task(task_id)
        if run_id not in t.runs:
            t.runs.append(run_id)
        self.recorded_runs.append((task_id, run_id))

    def create_task(self, spec: TaskSpec) -> CreatedTask:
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
            criteria=list(spec.criteria),  # type: ignore[arg-type]
        )
        self._tasks.append(task)
        created = CreatedTask(task=task)
        self.created.append(created)
        return created

    def check_criteria(self, task_id: str, ac: list[int], dod: list[int]) -> None:
        t = self.get_task(task_id)
        ac_sorted = sorted(set(ac))
        dod_sorted = sorted(set(dod))
        if not ac_sorted and not dod_sorted:
            return
        for items, numbers in ((t.criteria, set(ac_sorted)), (t.dod, set(dod_sorted))):
            for item in items:
                if item.number in numbers:
                    item.checked = True
        self.checked_criteria.append((task_id, ac_sorted, dod_sorted))

    def sync(self) -> None:
        self.sync_count += 1

    def _next_id(self) -> str:
        numbers = [int(m.group(1)) for t in self._tasks if (m := _TASK_NUMBER.fullmatch(t.id))]
        return f"TASK-{max(numbers, default=0) + 1}"


@dataclass(frozen=True)
class FakeWorkspaceState:
    lane: str
    path: Path
    exists: bool


DiffStatsFn = Callable[[Workspace], list[tuple[str, int, int]] | None]
CommitStatsFn = Callable[[Workspace, str, str], list[tuple[str, int, int]] | None]
HeadFn = Callable[[Workspace], str | None]
DirtyFn = Callable[[Workspace], bool | None]
ContainsFn = Callable[[Workspace, str], bool]
ReleaseFn = Callable[[Workspace], LaneRelease]


class FakeWorkspaceProvider:
    """Directory-backed fake `WorkspaceProvider` for core tests.

    Lanes live in `root` (when `shared=True`) or `root / lane` (when `shared=False`). Optional
    capabilities are enabled explicitly so tests can exercise both providers with and without them:
    - `commits=True`: sets synthetic `base_ref` and returns synthetic commit/snapshot refs from
      `head` and `snapshot` (or uses `head_fn` when given).
    - `copies=True`: exposes `checkout_copy` and `remove_copy` via a temporary directory copy.
    - `diff`: when set, exposes `diff_stats = diff`.
    - `commit_stats`: when set, exposes it as `commit_stats(ws, since, head)`.
    - `releasable=True` or `release_fn`: controls `release(ws)`.
    """

    contract_version = CONTRACT_VERSION

    def __init__(
        self,
        root: Path,
        *,
        name: str = "fake",
        shared: bool = True,
        commits: bool = False,
        copies: bool = False,
        diff: DiffStatsFn | None = None,
        commit_stats: CommitStatsFn | None = None,
        head_fn: HeadFn | None = None,
        dirty_fn: DirtyFn | None = None,
        contains_fn: ContainsFn | None = None,
        releasable: bool = False,
        release_fn: ReleaseFn | None = None,
    ) -> None:
        self.name = name
        self.root = root.resolve()
        self.shared = shared
        self._commits = commits
        self._head_fn = head_fn
        self._dirty_fn = dirty_fn
        self._contains_fn = contains_fn
        self._releasable = releasable
        self._release_fn = release_fn
        self._snapshot_seq = 0
        self.kept: list[tuple[str, str]] = []
        self.resets: list[tuple[str, str, str]] = []
        self.snapshots: list[tuple[str, str, str]] = []
        self.copies_made: list[Path] = []
        self.copies_removed: list[Path] = []
        if copies:
            self.checkout_copy = self._checkout_copy
            self.remove_copy = self._remove_copy
        if diff is not None:
            self.diff_stats = diff
        if commit_stats is not None:
            self.commit_stats = commit_stats
        if dirty_fn is not None or commits:
            self.dirty = self._dirty
        if contains_fn is not None or commits:
            self.contains = self._contains

    def lane_path(self, lane: str) -> Path:
        return self.root if self.shared else self.root / lane

    def acquire(self, lane: str, base_ref: str) -> Workspace:
        path = self.lane_path(lane)
        path.mkdir(parents=True, exist_ok=True)
        return Workspace(
            lane=lane,
            path=path,
            branch=f"fake/{lane}" if self._commits else None,
            base_ref=f"fake-sha-{base_ref}" if self._commits else None,
            base_name=base_ref,
            base_dir=self.root,
        )

    def describe(self, lane: str, base_ref: str | None = None) -> FakeWorkspaceState:
        path = self.lane_path(lane)
        return FakeWorkspaceState(lane=lane, path=path, exists=path.exists())

    def keep(self, ws: Workspace, label: str) -> list[str]:
        self.kept.append((ws.lane, label))
        return [f"refs/dop/kept/{label}"] if self._commits else []

    def reset(self, ws: Workspace, base_ref: str, label: str) -> list[str]:
        self.resets.append((ws.lane, base_ref, label))
        return self.keep(ws, label)

    def snapshot(self, ws: Workspace, label: str) -> str | None:
        if not self._commits:
            return None
        self._snapshot_seq += 1
        ref = f"refs/dop/snapshots/{label}-{self._snapshot_seq}"
        self.snapshots.append((ws.lane, label, ref))
        return ref

    def head(self, ws: Workspace) -> str | None:
        if self._head_fn is not None:
            return self._head_fn(ws)
        if not self._commits:
            return None
        return ws.base_ref or "fake-sha-HEAD"

    def _dirty(self, ws: Workspace) -> bool | None:
        if self._dirty_fn is not None:
            return self._dirty_fn(ws)
        return False if self._commits else None

    def _contains(self, ws: Workspace, commit: str) -> bool:
        if self._contains_fn is not None:
            return self._contains_fn(ws, commit)
        return self.head(ws) == commit

    def release(self, ws: Workspace) -> LaneRelease:
        if self._release_fn is not None:
            return self._release_fn(ws)
        if self._releasable and not self.shared:
            shutil.rmtree(ws.path, ignore_errors=True)
            return LaneRelease(released=True, reason=f"removed fake lane {ws.lane}")
        return LaneRelease(released=False, reason=f"the {self.name} workspace provider keeps its directories")

    def _checkout_copy(self, ws: Workspace, label: str) -> Workspace:
        copy_root = Path(tempfile.mkdtemp(prefix=f"dop-fake-copy-{ws.lane}-"))
        shutil.copytree(ws.path, copy_root, dirs_exist_ok=True)
        self.copies_made.append(copy_root)
        return Workspace(
            lane=ws.lane,
            path=copy_root,
            branch=ws.branch,
            base_ref=ws.base_ref,
            base_name=ws.base_name,
            base_dir=ws.base_dir,
        )

    def _remove_copy(self, copy: Workspace) -> None:
        self.copies_removed.append(copy.path)
        shutil.rmtree(copy.path, ignore_errors=True)
