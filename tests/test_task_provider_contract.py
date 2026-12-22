"""The TaskProvider contract kit (`dopflow.testing`), run for `FakeTaskProvider`, and checks that
the kit catches broken providers (including importing `dopflow.rules` or ignoring `StatusRule`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest

from dopflow import plugin, protocols
from dopflow.protocols import (
    CONTRACT_VERSION,
    StatusRule,
    Task,
)
from dopflow.rules import BuiltinRules, Rules
from dopflow.testing import (
    TASK_PROVIDER_CONTRACT_CHECKS,
    FakeStatusRule,
    FakeTaskProvider,
    TaskProviderContractCase,
    check_task_provider_contract,
)
from dopflow.testing.task_provider_contract import (
    check_claims_ready_task_once,
    check_delegates_status_to_status_rule,
    check_imports_no_dopflow_rules,
    check_lists_and_gets_tasks,
)


def _make_fake(tmp_dir: Path, status_rule: StatusRule) -> FakeTaskProvider:
    return FakeTaskProvider(
        [
            Task(
                id="TASK-1",
                title="First task",
                status="ready",
                criteria=["AC one"],
                dod=["DoD one"],
            )
        ]
    )


CASE = TaskProviderContractCase(
    name="fake",
    make_provider=_make_fake,
    ready_task_id="TASK-1",
    uses_status_rule=False,
    has_from_workflow=False,
)


def test_protocols_declares_status_rule_and_rules_extends_it() -> None:
    assert hasattr(protocols, "StatusRule")
    assert hasattr(plugin, "StatusRule")
    assert plugin.StatusRule is protocols.StatusRule
    assert protocols.StatusRule in Rules.__mro__
    # rules.py stays internal and outside the plugin API
    for private in ("Rules", "BuiltinRules", "Unit"):
        assert not hasattr(plugin, private)
        assert private not in plugin.__all__
    # BuiltinRules satisfies StatusRule
    rule: StatusRule = BuiltinRules(blocked_label="blocked")
    assert rule.canonical_status("Ready", [], {"ready": "Ready"}) == "ready"
    assert rule.canonical_status("Ready", ["blocked"], {"ready": "Ready"}) == "blocked"


@pytest.mark.parametrize("check", TASK_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_fake_task_provider_meets_the_contract(check: Any, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_task_provider_contract_runs_every_check(tmp_path: Path) -> None:
    check_task_provider_contract(CASE, tmp_path)


def test_the_kit_catches_a_provider_that_ignores_the_injected_status_rule(tmp_path: Path) -> None:
    """A provider that claims to map board statuses (`uses_status_rule=True`) must derive every
    task's canonical status through the `StatusRule` passed to it, not build its own."""

    class HardcodedStatusProvider(FakeTaskProvider):
        def __init__(self, status_rule: StatusRule) -> None:
            # ignores `status_rule` and hardcodes "ready"
            super().__init__([Task(id="TASK-1", title="T", status="ready")])

    case = TaskProviderContractCase(
        name="hardcoded",
        make_provider=lambda _tmp, rule: HardcodedStatusProvider(rule),
        ready_task_id="TASK-1",
        uses_status_rule=True,
        has_from_workflow=False,
    )
    with pytest.raises(AssertionError, match="StatusRule"):
        check_delegates_status_to_status_rule(case, tmp_path / "rule")


def test_the_kit_accepts_a_lazy_provider_that_calls_status_rule_in_get_task(tmp_path: Path) -> None:
    """A provider that resolves canonical status lazily in `get_task` (rather than eagerly in
    `__init__`) satisfies `check_delegates_status_to_status_rule`."""

    class LazyStatusProvider(FakeTaskProvider):
        def __init__(self, status_rule: StatusRule) -> None:
            super().__init__([Task(id="TASK-1", title="T", status="ready")])
            self._rule = status_rule

        def get_task(self, task_id: str) -> Task:
            task = super().get_task(task_id)
            status = self._rule.canonical_status("Ready", task.labels, {"ready": "Ready"})
            return task.model_copy(update={"status": status})

    case = TaskProviderContractCase(
        name="lazy",
        make_provider=lambda _tmp, rule: LazyStatusProvider(rule),
        ready_task_id="TASK-1",
        uses_status_rule=True,
        has_from_workflow=False,
    )
    check_delegates_status_to_status_rule(case, tmp_path / "lazy")


def test_the_kit_catches_a_provider_module_that_imports_dopflow_rules(tmp_path: Path) -> None:
    """Any task provider whose source file imports `dopflow.rules` or `BuiltinRules` fails the kit."""
    import importlib.util
    import sys

    mod_file = tmp_path / "bad_provider_mod.py"
    mod_file.write_text(
        "from dopflow.rules import BuiltinRules\n"
        "from dopflow.testing import FakeTaskProvider\n"
        "class BadProvider(FakeTaskProvider):\n"
        "    pass\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("bad_provider_mod", mod_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bad_provider_mod"] = module
    try:
        spec.loader.exec_module(module)
        case = TaskProviderContractCase(
            name="bad",
            make_provider=lambda _tmp, _rule: module.BadProvider([Task(id="TASK-1", title="T", status="ready")]),
            ready_task_id="TASK-1",
            uses_status_rule=False,
            has_from_workflow=False,
        )
        with pytest.raises(AssertionError, match=r"dopflow\.rules"):
            check_imports_no_dopflow_rules(case, tmp_path / "check")
    finally:
        sys.modules.pop("bad_provider_mod", None)


def test_the_kit_catches_broken_get_task_and_claim(tmp_path: Path) -> None:
    class Broken(FakeTaskProvider):
        contract_version: ClassVar[str] = CONTRACT_VERSION

        def get_task(self, task_id: str) -> Task:
            try:
                return super().get_task(task_id)
            except KeyError as exc:
                raise ValueError("missing") from exc

        def claim(self, task_id: str, owner: str) -> bool:
            return True

    case = TaskProviderContractCase(
        name="broken",
        make_provider=lambda _tmp, _rule: Broken([Task(id="TASK-1", title="T", status="ready")]),
        ready_task_id="TASK-1",
        uses_status_rule=False,
        has_from_workflow=False,
    )
    with pytest.raises(AssertionError, match="KeyError"):
        check_lists_and_gets_tasks(case, tmp_path / "get")
    with pytest.raises(AssertionError, match="in_progress"):
        check_claims_ready_task_once(case, tmp_path / "claim")


def test_fake_status_rule_maps_statuses_and_records_calls() -> None:
    rule = FakeStatusRule(blocked_label="waiting")
    assert rule.canonical_status("Ready", [], {"ready": "Ready", "done": "Done"}) == "ready"
    assert rule.canonical_status("Ready", ["waiting"], {"ready": "Ready", "done": "Done"}) == "blocked"
    assert rule.canonical_status("Done", ["waiting"], {"ready": "Ready", "done": "Done"}) == "done"
    assert len(rule.calls) == 3

    override = FakeStatusRule(override="in_review")
    assert override.canonical_status("Ready", [], {"ready": "Ready"}) == "in_review"
    assert len(override.calls) == 1
