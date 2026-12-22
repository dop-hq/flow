"""The unit plan: how a unit of several tasks splits into packages (ADR-0005).

A pool's `split:` module delivers the declared output `unit.packages` (`PLAN_KEY`), a `UnitPlan`.
The engine validates the plan against the unit's tasks (`check_plan`) before the first pass and
journals it; a pass then runs one package. Without a split, `default_plan` makes one package per task.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from dopflow.protocols import Task

PLAN_KEY = "unit.packages"
"""The declared output of a pool's `split:` module: a `UnitPlan`."""

LEFT_OUT_KIND = "question"
"""The park kind of a left-out task that names none."""


class Package(BaseModel):
    """Tasks that run as one pass: one plan, one test and implementation round, one gate, one review
    and one commit. `tasks` are task IDs in the order the pass works them, a dependency before its
    dependent; the first is the package's lead, the task its per-package keys (sessions, rounds) are
    held under. `reason` says why they belong together, for the people who read the plan."""

    tasks: list[str] = Field(min_length=1)
    reason: str = ""


class LeftOut(BaseModel):
    """A task the split keeps out of every package because a person must answer something first.
    The unit run parks it (`kind`, `reason`) and runs the packages without it."""

    task: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    kind: str = Field(default=LEFT_OUT_KIND, min_length=1)


class UnitPlan(BaseModel):
    """The value of `unit.packages`: the packages in the order they run, and the tasks left out."""

    packages: list[Package]
    left_out: list[LeftOut] = Field(default_factory=list)


class PlanRefused(ValueError):
    """The split does not hold for the unit's tasks; the message says why."""


def default_plan(task_ids: Sequence[str]) -> UnitPlan:
    """One package per task, in the order given."""
    return UnitPlan(packages=[Package(tasks=[t]) for t in task_ids])


def parse_plan(value: Any) -> UnitPlan:
    """`value` as a `UnitPlan`; raise `PlanRefused` when its shape is wrong."""
    if not isinstance(value, dict):
        raise PlanRefused(f"{PLAN_KEY} is not an object with packages and left_out")
    try:
        return UnitPlan.model_validate(value)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err["loc"])
        raise PlanRefused(f"{PLAN_KEY} {where}: {err['msg']}") from exc


def check_plan(
    plan: UnitPlan,
    tasks: Sequence[Task],
    *,
    arm_of: Callable[[Task], str] | None = None,
) -> list[list[str]]:
    """The packages of `plan` as lists of task IDs, after the checks the engine owns:

    - every named task belongs to the unit, and each is named once, in a package or as left out;
    - every task of the unit is named: a task is left out only by saying so in `left_out`;
    - at least one package remains;
    - a task comes after the tasks of the unit it depends on, within its package and across packages,
      and no remaining task depends on a left-out one;
    - a package holds tasks of one tier and, with `arm_of`, of one experiment arm, so the route and
      the flow of the whole package are well defined.

    Raise `PlanRefused` naming the first problem."""
    by_id = {t.id: t for t in tasks}
    seen: dict[str, str] = {}

    def claim(task_id: str, where: str) -> None:
        if task_id not in by_id:
            raise PlanRefused(f"{where} names {task_id}, which is not a task of the unit ({', '.join(by_id)})")
        if task_id in seen:
            raise PlanRefused(f"{task_id} is named twice: in {seen[task_id]} and in {where}")
        seen[task_id] = where

    for number, package in enumerate(plan.packages, start=1):
        for task_id in package.tasks:
            claim(task_id, f"package {number}")
    for entry in plan.left_out:
        claim(entry.task, "left_out")
    unnamed = [t for t in by_id if t not in seen]
    if unnamed:
        raise PlanRefused(
            f"{', '.join(unnamed)} {'is' if len(unnamed) == 1 else 'are'} in no package and not in left_out; "
            "a task is left out only by naming it in left_out with a reason"
        )
    if not plan.packages:
        raise PlanRefused("the split holds no package: every task is left out")

    left = {e.task for e in plan.left_out}
    done: set[str] = set()
    for number, package in enumerate(plan.packages, start=1):
        for task_id in package.tasks:
            for dep in by_id[task_id].dependencies:
                if dep in left:
                    raise PlanRefused(f"{task_id} depends on {dep}, which is left out")
                if dep in by_id and dep not in done and dep not in package.tasks[: package.tasks.index(task_id)]:
                    raise PlanRefused(
                        f"{task_id} (package {number}) depends on {dep}, which does not run before it"
                    )
        done.update(package.tasks)
        first = by_id[package.tasks[0]]
        for task_id in package.tasks[1:]:
            task = by_id[task_id]
            if task.tier != first.tier:
                raise PlanRefused(
                    f"package {number} mixes tiers: {first.id} is {first.tier or 'without tier'}, "
                    f"{task_id} is {task.tier or 'without tier'}; one package has one route"
                )
            if arm_of is not None and arm_of(task) != arm_of(first):
                raise PlanRefused(
                    f"package {number} mixes experiment arms: {first.id} runs {arm_of(first)}, "
                    f"{task_id} runs {arm_of(task)}; one package walks one flow"
                )
    return [list(p.tasks) for p in plan.packages]


def package_of(packages: Sequence[Sequence[str]], task_id: str) -> list[str] | None:
    """The package that holds `task_id`, or None."""
    return next((list(p) for p in packages if task_id in p), None)


def describe(packages: Sequence[Sequence[str]]) -> str:
    """`T-1 + T-2, T-3`: the packages in one line, tasks of a package joined by `+`."""
    return ", ".join(" + ".join(p) for p in packages)


def details_of(tasks: Sequence[Task], *, flow_of: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Each task as the split reads it (`{{unit.details}}`): what decides which tasks belong together."""
    return [
        {
            "id": t.id,
            "title": t.title,
            "description": t.description,
            "notes": t.meta.get("notes", ""),
            "kind": t.kind,
            "tier": t.tier,
            "labels": list(t.labels),
            "paths": list(t.paths),
            "dependencies": list(t.dependencies),
            "criteria": [{"number": c.number, "text": c.text, "verifier": c.verifier} for c in t.criteria],
            "dod": [{"number": c.number, "text": c.text, "verifier": c.verifier} for c in t.dod],
            **({"flow": flow_of[t.id]} if flow_of and t.id in flow_of else {}),
        }
        for t in tasks
    ]
