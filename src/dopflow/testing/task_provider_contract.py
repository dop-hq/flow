"""Contract kit for `TaskProvider`s: checks of the behaviour `dopflow.plugin.TaskProvider` promises,
including that no task provider imports `dopflow.rules` or builds a status rule of its own.

A provider package describes its provider in a `TaskProviderContractCase` and runs every check,
for example with pytest:

    @pytest.mark.parametrize("check", TASK_PROVIDER_CONTRACT_CHECKS, ids=lambda c: c.__name__)
    def test_contract(check, tmp_path):
        check(MY_CASE, tmp_path)

A check returns None when the provider meets that point and raises AssertionError when it does not.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dopflow.plugin import CreatedTask, StatusRule, Task, TaskProvider, TaskSpec
from dopflow.plugins import contract_compatible
from dopflow.testing.fake_providers import FakeStatusRule


@dataclass
class TaskProviderContractCase:
    """A `TaskProvider` under the contract.

    `make_provider(tmp_dir, status_rule)` builds a provider inside `tmp_dir` pre-populated with at
    least one `ready` task (`ready_task_id`, default `"TASK-1"`), passing `status_rule` when the
    provider maps board-native statuses. `uses_status_rule` says whether the provider derives task
    statuses via `StatusRule.canonical_status` (providers whose board stores canonical statuses
    directly set it to False). `has_from_workflow` says whether the class exposes the entry-point
    constructor hook `from_workflow`.
    """

    name: str
    make_provider: Callable[[Path, StatusRule], TaskProvider]
    ready_task_id: str = "TASK-1"
    uses_status_rule: bool = False
    has_from_workflow: bool = True


def _fresh(tmp_path: Path, label: str) -> Path:
    path = tmp_path / label
    path.mkdir(parents=True, exist_ok=False)
    return path


def _rules_import_violations(source: str, filename: str) -> list[str]:
    """Any import of `dopflow.rules` or `BuiltinRules` in `source`."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "dopflow.rules" or alias.name.startswith("dopflow.rules."):
                    found.append(f"{filename}:{node.lineno} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                if (
                    mod == "dopflow.rules"
                    or mod.startswith("dopflow.rules.")
                    or full == "dopflow.rules"
                    or alias.name in {"BuiltinRules", "Rules"}
                ):
                    found.append(f"{filename}:{node.lineno} imports {full}")
    return found


def check_declares_identity_and_contract(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """The provider names itself, declares a compatible `contract_version`, exposes `capabilities`
    as a set of strings, and (for entry-point providers) defines `from_workflow`."""
    provider = case.make_provider(_fresh(tmp_path, "id"), FakeStatusRule())
    assert isinstance(provider.name, str) and provider.name, "provider.name is a non-empty string"
    assert isinstance(provider.contract_version, str) and contract_compatible(provider.contract_version), (
        f"incompatible contract_version: {provider.contract_version!r}"
    )
    assert isinstance(provider.capabilities, set), "capabilities is a set"
    assert all(isinstance(c, str) for c in provider.capabilities), "capabilities holds strings"
    if case.has_from_workflow:
        assert callable(getattr(type(provider), "from_workflow", None)), (
            "an entry-point task provider defines `from_workflow`"
        )


def check_imports_no_dopflow_rules(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """No task provider imports `dopflow.rules` or `BuiltinRules`."""
    provider = case.make_provider(_fresh(tmp_path, "plain"), FakeStatusRule())
    src_file = inspect.getsourcefile(type(provider))
    assert src_file is not None, f"could not locate source file for {type(provider)}"
    path = Path(src_file)
    files = sorted(path.parent.glob("*.py")) if (path.parent / "__init__.py").is_file() else [path]
    violations: list[str] = []
    for f in files:
        if f.name == "__init__.py" and not f.read_text(encoding="utf-8").strip():
            continue
        violations.extend(_rules_import_violations(f.read_text(encoding="utf-8"), str(f)))
    assert not violations, "task provider imports dopflow.rules:\n" + "\n".join(violations)


def check_delegates_status_to_status_rule(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """A task provider that maps board-native statuses derives every task's canonical status through
    the `StatusRule` passed to it, never building or hardcoding a rule of its own."""
    if not case.uses_status_rule:
        return
    sentinel = FakeStatusRule(override="in_review")
    mapped = case.make_provider(_fresh(tmp_path, "override"), sentinel)
    task = mapped.get_task(case.ready_task_id)
    assert sentinel.calls, (
        "provider with uses_status_rule=True never called StatusRule.canonical_status"
    )
    assert task.status == "in_review", (
        f"provider ignored StatusRule.canonical_status: got {task.status!r}, expected 'in_review'"
    )


def check_lists_and_gets_tasks(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """`list_tasks` and `get_task` return canonical `Task`s, `list_tasks` filters by status, and
    `get_task` raises `KeyError` for an unknown ID."""
    provider = case.make_provider(_fresh(tmp_path, "read"), FakeStatusRule())
    tasks = provider.list_tasks()
    assert any(t.id == case.ready_task_id for t in tasks), f"ready task {case.ready_task_id} in list_tasks()"
    ready = provider.list_tasks({"status": "ready"})
    assert any(t.id == case.ready_task_id for t in ready), "list_tasks({status: ready}) includes ready task"
    done = provider.list_tasks({"status": "done"})
    assert all(t.id != case.ready_task_id for t in done), "list_tasks({status: done}) excludes ready task"
    task = provider.get_task(case.ready_task_id)
    assert isinstance(task, Task) and task.id == case.ready_task_id and task.status == "ready"
    try:
        provider.get_task("NO-SUCH-TASK-99999")
    except KeyError:
        pass
    except Exception as exc:
        raise AssertionError(f"get_task must raise KeyError for an unknown task, got {type(exc).__name__}") from exc
    else:
        raise AssertionError("get_task returned a task for an unknown ID instead of raising KeyError")


def check_claims_ready_task_once(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """`claim` moves a `ready` task to `in_progress` and returns True, then returns False on a
    second claim."""
    provider = case.make_provider(_fresh(tmp_path, "claim"), FakeStatusRule())
    assert provider.claim(case.ready_task_id, "lane-1") is True, "claiming a ready task returns True"
    assert provider.get_task(case.ready_task_id).status == "in_progress", (
        "claimed task reads as in_progress"
    )
    assert provider.claim(case.ready_task_id, "lane-2") is False, (
        "claiming an already in_progress task returns False"
    )


def check_updates_status_and_labels(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """`set_status` writes the canonical status and `edit_labels` adds and removes labels without
    duplicates."""
    provider = case.make_provider(_fresh(tmp_path, "update"), FakeStatusRule())
    provider.set_status(case.ready_task_id, "in_review", note="ready for review", owner="lane-1")
    assert provider.get_task(case.ready_task_id).status == "in_review"
    provider.edit_labels(case.ready_task_id, ["alpha", "beta"], [])
    labels = provider.get_task(case.ready_task_id).labels
    assert "alpha" in labels and "beta" in labels
    provider.edit_labels(case.ready_task_id, ["beta", "gamma"], ["alpha"])
    labels = provider.get_task(case.ready_task_id).labels
    assert "alpha" not in labels and "gamma" in labels and labels.count("beta") == 1


def check_adds_comment(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """`add_comment` accepts a comment body for an existing task."""
    provider = case.make_provider(_fresh(tmp_path, "comment"), FakeStatusRule())
    provider.add_comment(case.ready_task_id, "contract comment\n---\nsecond line")


def check_appends_note_when_capable(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """A provider offering `append_note` appends a note without changing status or labels."""
    provider = case.make_provider(_fresh(tmp_path, "note"), FakeStatusRule())
    append_note = getattr(provider, "append_note", None)
    if append_note is None:
        return
    before = provider.get_task(case.ready_task_id)
    before_status, before_labels = before.status, list(before.labels)
    append_note(case.ready_task_id, "contract note")
    after = provider.get_task(case.ready_task_id)
    assert after.status == before_status, "append_note must not change status"
    assert after.labels == before_labels, "append_note must not change labels"


def check_creates_task_when_capable(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """A provider declaring `can_create` creates a task from a `TaskSpec`, assigns its ID, returns
    a `CreatedTask`, and makes the new task readable through `get_task`."""
    provider = case.make_provider(_fresh(tmp_path, "create"), FakeStatusRule())
    if "can_create" not in provider.capabilities:
        return
    spec = TaskSpec(
        title="Created by contract",
        description="task created by contract kit",
        criteria=["criterion one"],
        status="ready",
        labels=["contract"],
        kind="task",
    )
    created = provider.create_task(spec)
    assert isinstance(created, CreatedTask), "create_task returns CreatedTask"
    assert isinstance(created.task, Task) and created.task.id, "created task carries a non-empty ID"
    assert created.task.title == spec.title
    assert created.task.status == "ready"
    accounted = set(created.task.labels) | set(created.labels_dropped)
    assert set(spec.labels) <= accounted, "every spec label is either on the task or in labels_dropped"
    fetched = provider.get_task(created.task.id)
    assert fetched.id == created.task.id and fetched.title == spec.title


def check_checks_criteria_when_capable(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """A provider declaring `can_check_criteria` ticks the requested criteria items on the board."""
    provider = case.make_provider(_fresh(tmp_path, "criteria"), FakeStatusRule())
    if "can_check_criteria" not in provider.capabilities:
        return
    task = provider.get_task(case.ready_task_id)
    ac_nums = [item.number for item in task.criteria[:1]]
    dod_nums = [item.number for item in task.dod[:1]]
    assert ac_nums or dod_nums, "a provider with can_check_criteria needs a task with criteria or dod in the case"
    provider.check_criteria(case.ready_task_id, ac_nums, dod_nums)
    updated = provider.get_task(case.ready_task_id)
    for num in ac_nums:
        item = next(c for c in updated.criteria if c.number == num)
        assert item.checked is True, f"ac #{num} was not marked checked"
    for num in dod_nums:
        item = next(d for d in updated.dod if d.number == num)
        assert item.checked is True, f"dod #{num} was not marked checked"


def check_sync_succeeds(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """`sync` refreshes the provider without losing the ready task."""
    provider = case.make_provider(_fresh(tmp_path, "sync"), FakeStatusRule())
    provider.sync()
    assert provider.get_task(case.ready_task_id).id == case.ready_task_id


TASK_PROVIDER_CONTRACT_CHECKS: list[Callable[[TaskProviderContractCase, Path], None]] = [
    check_declares_identity_and_contract,
    check_imports_no_dopflow_rules,
    check_delegates_status_to_status_rule,
    check_lists_and_gets_tasks,
    check_claims_ready_task_once,
    check_updates_status_and_labels,
    check_adds_comment,
    check_appends_note_when_capable,
    check_creates_task_when_capable,
    check_checks_criteria_when_capable,
    check_sync_succeeds,
]


def check_task_provider_contract(case: TaskProviderContractCase, tmp_path: Path) -> None:
    """Run every check of `TASK_PROVIDER_CONTRACT_CHECKS` against `case`, each in its own directory."""
    for check in TASK_PROVIDER_CONTRACT_CHECKS:
        check(case, tmp_path / check.__name__)
