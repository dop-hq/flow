"""Rules that decide a task's canonical status, which tasks dopflow picks up, which form a unit, and
whether an admitted task may start now.

`Rules` is the one interface for all four rule sets; `BuiltinRules` implements it in code with
defaults that suit a board like dopflow's own. A rule language can implement the same interface.

Layering (ADR-0001 P5): a task provider calls `canonical_status` with its board's own status and
labels, against a status map it owns. Intake, unit and start rules see only canonical `Task` fields.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Literal, Protocol, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dopflow.choices import PoolOrder
from dopflow.protocols import CanonicalStatus, StatusRule, Task, TaskProvider

log = logging.getLogger(__name__)

CANONICAL_STATUSES: tuple[str, ...] = get_args(CanonicalStatus)
UnitBy = Literal["task", "parent", "label"]
ConflictRule = Literal["hard-paths", "none"]
OrderSource = Literal["workflow", "cli"]
_GLOB_CHARS = "*?["


class Unit(BaseModel):
    """Tasks dopflow schedules together; `id` names the unit, `tasks` holds task ids in board order."""

    id: str
    tasks: list[str]


class IntakeConfig(BaseModel):
    """Which tasks dopflow picks up: a canonical status in `status`, every label in `labels`, and
    no label in `exclude_labels`."""

    model_config = ConfigDict(extra="forbid")

    status: list[CanonicalStatus] = Field(default_factory=lambda: ["ready"])  # type: ignore[arg-type]
    labels: list[str] = Field(default_factory=list)
    exclude_labels: list[str] = Field(default_factory=list)


class UnitConfig(BaseModel):
    """Which tasks form a unit: each task alone (`task`), by parent task (`parent`), or by a label
    starting with `label_prefix` (`label`). A task without a parent or such a label is its own unit."""

    model_config = ConfigDict(extra="forbid")

    by: UnitBy = "task"
    label_prefix: str | None = None

    @model_validator(mode="after")
    def _label_needs_prefix(self) -> UnitConfig:
        if self.by == "label" and not self.label_prefix:
            raise ValueError("units.by: label needs units.label_prefix")
        return self


class Rules(StatusRule, Protocol):
    """The rule sets for canonical status, intake, unit formation and start.

    Extends `dopflow.protocols.StatusRule` with the core's intake, unit and start rules."""

    def intake(self, task: Task) -> str | None:
        """None when dopflow picks the task up, else the reason it does not."""
        ...

    def units(self, tasks: Sequence[Task]) -> list[Unit]:
        """Partition `tasks` into units, in the order each unit's first task appears."""
        ...

    def start(
        self,
        task: Task,
        board: Sequence[Task],
        running: Sequence[Task],
        *,
        provider: TaskProvider | None = None,
        would_start: Collection[str] | None = None,
    ) -> str | None:
        """None when the admitted `task` may start now, else the reason it waits. `board` holds the
        provider's active tasks, `running` the tasks of the units running now, and `provider` lets
        start rules resolve dependencies absent from `board` via `TaskProvider.get_task`.

        `would_start` words the reason for a preview of a simulated start: it holds the ids of the
        tasks of `running` that the simulation starts, and no reason calls a task running. None
        words it for a scheduler that runs the tasks."""
        ...


def is_done(task: Task) -> bool:
    """Whether the board shows the work of `task` as done."""
    return task.status == "done"


class BuiltinRules:
    """`Rules` in code: status by map and blocked label, intake by status and labels, units by
    task, parent or label prefix, start by dependencies and (with `hard-paths`) path overlap."""

    def __init__(
        self,
        *,
        blocked_label: str | None = None,
        intake: IntakeConfig | None = None,
        units: UnitConfig | None = None,
        conflict_rule: ConflictRule = "hard-paths",
    ) -> None:
        self.blocked_label = blocked_label
        self.intake_config = intake or IntakeConfig()
        self.unit_config = units or UnitConfig()
        self.conflict_rule = conflict_rule

    def canonical_status(
        self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str | Sequence[str]]
    ) -> CanonicalStatus:
        reverse = {
            board.lower(): canonical
            for canonical, boards in status_map.items()
            for board in ([boards] if isinstance(boards, str) else boards)
        }
        status: CanonicalStatus = reverse.get(board_status.lower(), "todo")  # type: ignore[assignment]
        if self.blocked_label and status != "done" and self.blocked_label in labels:
            return "blocked"
        return status

    def intake(self, task: Task) -> str | None:
        allowed = self.intake_config.status
        if task.status not in allowed:
            return f"status {task.status}, intake takes {', '.join(allowed)}"
        missing = [lab for lab in self.intake_config.labels if lab not in task.labels]
        if missing:
            return f"lacks label {', '.join(missing)}"
        excluded = [lab for lab in self.intake_config.exclude_labels if lab in task.labels]
        if excluded:
            return f"has excluded label {', '.join(excluded)}"
        return None

    def _unit_key(self, task: Task) -> str:
        cfg = self.unit_config
        if cfg.by == "parent":
            return task.parent_id or task.id
        if cfg.by == "label":
            assert cfg.label_prefix is not None
            return next((lab for lab in task.labels if lab.startswith(cfg.label_prefix)), task.id)
        return task.id

    def units(self, tasks: Sequence[Task]) -> list[Unit]:
        grouped: dict[str, list[str]] = {}
        for task in tasks:
            grouped.setdefault(self._unit_key(task), []).append(task.id)
        return [Unit(id=key, tasks=ids) for key, ids in grouped.items()]

    def start(
        self,
        task: Task,
        board: Sequence[Task],
        running: Sequence[Task],
        *,
        provider: TaskProvider | None = None,
        would_start: Collection[str] | None = None,
    ) -> str | None:
        by_id = {t.id: t for t in board}
        for dep in task.dependencies:
            other = by_id.get(dep)
            if other is None:
                if provider is None:
                    return f"dependency {dep} not found on the board"
                try:
                    other = provider.get_task(dep)
                except KeyError:
                    return f"dependency {dep} not found on the board"
                except Exception as exc:  # noqa: BLE001 - whether the dependency is met is unknown
                    return f"dependency {dep} cannot be read: {exc}"
                if other.status == "done":
                    log.info(
                        "task %s: dependency %s resolved %s (done); treating as met",
                        task.id,
                        dep,
                        "as archived" if other.meta.get("archived") else "via provider",
                    )
            if other.status != "done":
                if would_start is not None and dep in would_start:
                    return f"dependency {dep} would start first, not done"
                return f"dependency {dep} is {other.status}, not done"
        if self.conflict_rule == "hard-paths":
            for other in running:
                if other.id == task.id:
                    continue
                for mine in task.paths:
                    for theirs in other.paths:
                        if paths_overlap(mine, theirs):
                            if would_start is None:
                                holder = f"running task {other.id}"
                            elif other.id in would_start:
                                holder = f"task {other.id}, which would start first"
                            else:
                                holder = f"in-progress task {other.id}"
                            return f"path {mine} overlaps {theirs} of {holder}"
        return None


CANONICAL_FILTER_KEYS: tuple[str, ...] = ("status", "label", "labels", "kind", "tier", "parent")
"""The `--intake` keys that name a `Task` field; every other key names a `task.meta` entry."""


@dataclass(frozen=True)
class IntakeFilter:
    """One `--intake` clause, `<field>=<value>` or `<field>!=<value>`; `str` gives it back."""

    field: str
    op: Literal["=", "!="]
    value: str

    def __str__(self) -> str:
        return f"{self.field}{self.op}{self.value}"

    def meets(self, task: Task) -> bool:
        """`=` holds when the field is the value or, for a list, holds it; `!=` is its negation.
        Matching is exact; a task without the field never meets `=` and always meets `!=`."""
        return (self.value in filter_values(task, self.field)) == (self.op == "=")


def split_clause(clause: str) -> tuple[str, Literal["=", "!="], str] | None:
    """The key, operator and value of `clause`, split at its first `=` or `!=` and without the blanks
    around key and value; None without an operator."""
    key, equals, value = clause.partition("=")
    if not equals:
        return None
    if key.endswith("!"):
        return key[:-1].strip(), "!=", value.strip()
    return key.strip(), "=", value.strip()


def parse_intake_filters(values: Sequence[str]) -> tuple[IntakeFilter, ...]:
    """The clauses of `values`, each one clause or several separated by commas, without repeats.

    Raises:
        ValueError: a clause has no `=` or `!=`, or an empty key or value.
    """
    found: dict[IntakeFilter, None] = {}
    for entry in values:
        for clause in entry.split(","):
            parts = split_clause(clause)
            if parts is None or not parts[0] or not parts[2]:
                raise ValueError(f"--intake '{entry}': '{clause}' is no <field>=<value> or <field>!=<value>")
            found[IntakeFilter(*parts)] = None
    return tuple(found)


def _text(value: Any) -> str:
    """A scalar of `task.meta` as `--intake` compares it; empty for none."""
    if value is None or isinstance(value, dict):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def filter_values(task: Task, key: str) -> list[str]:
    """The values `task` has for the `--intake` key `key`: the items of a list field, else its one
    value; empty when the task lacks the field."""
    value: Any
    if key in ("label", "labels"):
        value = task.labels
    elif key == "parent":
        value = task.parent_id
    elif key in CANONICAL_FILTER_KEYS:
        value = getattr(task, key)
    else:
        value = task.meta.get(key)
    items = value if isinstance(value, list | tuple) else [value]
    return [text for item in items if (text := _text(item))]


def unknown_filter_keys(filters: Sequence[IntakeFilter], board: Sequence[Task]) -> list[str]:
    """The keys of `filters` that are no canonical field and that no task of `board` carries."""
    keys = dict.fromkeys(f.field for f in filters if f.field not in CANONICAL_FILTER_KEYS)
    return [k for k in keys if not any(k in task.meta for task in board)]


class _FilteredRules:
    """`base` with its intake narrowed by `filters`."""

    def __init__(self, base: Rules, filters: tuple[IntakeFilter, ...]) -> None:
        self.base = base
        self.filters = filters

    def canonical_status(
        self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str | Sequence[str]]
    ) -> CanonicalStatus:
        return self.base.canonical_status(board_status, labels, status_map)

    def intake(self, task: Task) -> str | None:
        if (reason := self.base.intake(task)) is not None:
            return reason
        unmet = next((f for f in self.filters if not f.meets(task)), None)
        return None if unmet is None else f"does not meet --intake {unmet}"

    def units(self, tasks: Sequence[Task]) -> list[Unit]:
        return self.base.units(tasks)

    def start(
        self,
        task: Task,
        board: Sequence[Task],
        running: Sequence[Task],
        *,
        provider: TaskProvider | None = None,
        would_start: Collection[str] | None = None,
    ) -> str | None:
        return self.base.start(task, board, running, provider=provider, would_start=would_start)


def filtered(rules: Rules, filters: Sequence[IntakeFilter]) -> Rules:
    """`rules`, admitting only what also meets every filter; `rules` itself without filters."""
    return _FilteredRules(rules, tuple(filters)) if filters else rules


def in_dependency_order(tasks: Sequence[Task]) -> list[Task]:
    """`tasks` with each task after the tasks it depends on, as far as those are among `tasks`; tasks
    that depend on no one else keep their order. Raises `ValueError` naming the tasks of a cycle."""
    ids = {t.id for t in tasks}
    placed: set[str] = set()
    ordered: list[Task] = []
    remaining = list(tasks)
    while remaining:
        ready = next((t for t in remaining if all(d in placed or d not in ids or d == t.id for d in t.dependencies)), None)
        if ready is None:
            raise ValueError(f"tasks {', '.join(t.id for t in remaining)} depend on each other")
        remaining.remove(ready)
        placed.add(ready.id)
        ordered.append(ready)
    return ordered


def _norm(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/")


def _is_glob(path: str) -> bool:
    return any(c in path for c in _GLOB_CHARS)


def _literal_ends(segment: str) -> tuple[str, str]:
    """The literal text of a glob `segment` before its first and after its last glob character; a
    character class ends at its `]`."""
    head = segment[: min(segment.index(c) for c in _GLOB_CHARS if c in segment)]
    end = max(segment.rfind("*"), segment.rfind("?"), segment.rfind("]") if "[" in segment else -1)
    return head, segment[end + 1 :]


def _segments_overlap(a: str, b: str) -> bool:
    """Whether one path segment can name the same entry as another. Two glob segments overlap unless
    their literal heads or tails rule it out (`*.py` and `*.md` do not)."""
    a_glob, b_glob = _is_glob(a), _is_glob(b)
    if not a_glob and not b_glob:
        return a == b
    if a_glob and not b_glob:
        return fnmatchcase(b, a)
    if b_glob and not a_glob:
        return fnmatchcase(a, b)
    a_head, a_tail = _literal_ends(a)
    b_head, b_tail = _literal_ends(b)
    heads = a_head.startswith(b_head) or b_head.startswith(a_head)
    tails = a_tail.endswith(b_tail) or b_tail.endswith(a_tail)
    return heads and tails


def _parts_overlap(a: list[str], b: list[str]) -> bool:
    """Segment lists overlap when they match segment by segment until one runs out (a directory and
    what lies below it); `**` stands for zero or more segments."""
    if not a or not b:
        return True
    if a[0] == "**":
        return _parts_overlap(a[1:], b) or _parts_overlap(a, b[1:])
    if b[0] == "**":
        return _parts_overlap(a, b[1:]) or _parts_overlap(a[1:], b)
    return _segments_overlap(a[0], b[0]) and _parts_overlap(a[1:], b[1:])


def paths_overlap(a: str, b: str) -> bool:
    """Two declared paths overlap when some file can lie under both: they are equal, one is a
    directory prefix of the other, or a glob matches the other or a directory above it. Globs match
    segment by segment (`*` stays within one segment, `**` spans any number); two globs overlap
    unless their literal parts rule it out."""
    a, b = _norm(a), _norm(b)
    return _parts_overlap([p for p in a.split("/") if p], [p for p in b.split("/") if p])


def select_tasks(tasks: Sequence[Task], rules: Rules) -> tuple[list[Task], list[tuple[Task, str]]]:
    """Tasks the intake admits, and each other task with the reason it is skipped."""
    admitted: list[Task] = []
    skipped: list[tuple[Task, str]] = []
    for task in tasks:
        reason = rules.intake(task)
        if reason is None:
            admitted.append(task)
        else:
            skipped.append((task, reason))
    return admitted, skipped


def waiting_tasks(
    admitted: Sequence[Task],
    board: Sequence[Task],
    running: Sequence[Task],
    rules: Rules,
    *,
    moved: Collection[str] = (),
    provider: TaskProvider | None = None,
    would_start: Collection[str] | None = None,
) -> tuple[list[Task], list[tuple[Task, str]]]:
    """Admitted tasks that may start now, and each other admitted task with the reason it waits. A
    task in `moved` (`dop move`) is asked to start without running tasks, so only what the board
    says (its dependencies) holds it back, not the paths of the running ones. `would_start` words the
    reasons for a preview (`Rules.start`)."""
    ready: list[Task] = []
    waiting: list[tuple[Task, str]] = []
    for task in admitted:
        held_by = () if task.id in moved else running
        reason = rules.start(task, board, held_by, provider=provider, would_start=would_start)
        if reason is None:
            ready.append(task)
        else:
            waiting.append((task, reason))
    return ready, waiting


def start_order(
    admitted: Sequence[Task],
    board: Sequence[Task],
    running: Sequence[Task],
    rules: Rules,
    lanes: int,
    *,
    taken: int = 0,
    moved: Collection[str] = (),
    provider: TaskProvider | None = None,
    preview: bool = False,
) -> tuple[list[Task], list[tuple[Task, str]]]:
    """The admitted tasks a scheduler with `lanes` lanes, `taken` of them busy, starts first, and
    each other admitted task with the reason it waits. Follows the scheduler's pick: the first task
    of the first unit `waiting_tasks` lets start, again until the lanes are full or no task may
    start; each started task then counts as running for the start rule and reads `in_progress` on
    the board, as after its start transition. A task in `moved` waits for no running task's paths
    and comes first, so the next free lane starts it once its dependencies are met. With `preview`
    the reasons read as those of a simulated start, for `dop plan`, which starts nothing."""
    started: list[Task] = []
    pending = sorted(admitted, key=lambda t: t.id not in moved)
    sim_board = list(board)
    while taken + len(started) < lanes:
        startable, _ = waiting_tasks(pending, sim_board, [*running, *started], rules, moved=moved, provider=provider)
        units = rules.units(startable)
        if not units:
            break
        first = next(t for t in startable if t.id == units[0].tasks[0])
        started.append(first)
        pending.remove(first)
        sim_board = [t.model_copy(update={"status": "in_progress"}) if t.id == first.id else t for t in sim_board]
    startable, waiting = waiting_tasks(
        pending,
        sim_board,
        [*running, *started],
        rules,
        moved=moved,
        provider=provider,
        would_start={t.id for t in started} if preview else None,
    )
    full = "waits: no free slot" if preview else f"every lane is taken ({lanes} of {lanes})"
    lane_waits = [(t, full) for t in startable]
    order = {t.id: i for i, t in enumerate(pending)}
    return started, sorted([*waiting, *lane_waits], key=lambda tw: order[tw[0].id])


def unit_ranks(units: Mapping[str, Sequence[Task]]) -> dict[str, tuple[int, int]]:
    """Per unit of a pool, `(rank, dependants)`: the length of the longest chain of pool units that
    depend on it, directly or transitively, each unit counting 1, and how many pool units depend on
    it transitively. A unit depends on another when a task of it lists a task of the other as a
    dependency; only `Task.dependencies` within the pool are read."""
    owner = {t.id: u for u, ts in units.items() for t in ts}
    dependants: dict[str, set[str]] = {u: set() for u in units}
    for u, ts in units.items():
        for t in ts:
            for dep in t.dependencies:
                if (d := owner.get(dep)) is not None and d != u:
                    dependants[d].add(u)
    chain: dict[str, int] = {}

    def longest(u: str, path: frozenset[str]) -> int:
        """Units in the longest chain from `u` along dependants; a cycle is cut where it closes."""
        if u not in chain:
            chain[u] = 1 + max((longest(d, path | {u}) for d in dependants[u] if d not in path | {u}), default=0)
        return chain[u]

    def reach(u: str) -> int:
        seen: set[str] = set()
        todo = [u]
        while todo:
            for d in dependants[todo.pop()]:
                if d != u and d not in seen:
                    seen.add(d)
                    todo.append(d)
        return len(seen)

    return {u: (longest(u, frozenset()), reach(u)) for u in units}


def pool_start_order(units: Mapping[str, Sequence[Task]], order: PoolOrder) -> list[str]:
    """The unit IDs of a pool in the order it starts them, among those that may start. `board`
    keeps the order of `units`; `critical-path` puts the unit heading the longest chain first, ties
    to the unit with more transitive dependants, then to board order. `dop plan` and the pool call
    this one function."""
    ids = list(units)
    if order == "board":
        return ids
    ranks = unit_ranks(units)
    position = {u: i for i, u in enumerate(ids)}
    return sorted(ids, key=lambda u: (-ranks[u][0], -ranks[u][1], position[u]))
