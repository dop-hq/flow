"""The backlog-md task provider meets the TaskProvider contract kit (`dopflow.testing`), including
deriving canonical statuses strictly through the injected `StatusRule`."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from dopflow.plugin import StatusRule
from dopflow.testing import (
    TASK_PROVIDER_CONTRACT_CHECKS,
    TaskProviderContractCase,
    check_task_provider_contract,
)
from dopflow_backlog_md.provider import BacklogMdProvider

SAMPLE_TASK = """---
id: TASK-1
title: First task
status: Ready
---

## Description
<!-- SECTION:DESCRIPTION:BEGIN -->
Sample task for contract checks.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 First criterion
<!-- AC:END -->

## Definition of Done
<!-- DOD:BEGIN -->
- [ ] #1 First DoD
<!-- DOD:END -->
"""


def _make_backlog_md(tmp_dir: Path, status_rule: StatusRule) -> BacklogMdProvider:
    tasks_dir = tmp_dir / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tmp_dir / ".backlog" / "config.yml").write_text("project: contract\n", encoding="utf-8")
    (tasks_dir / "task-1 - First-task.md").write_text(SAMPLE_TASK, encoding="utf-8")
    seq = [1]

    def fake_backlog(args: Sequence[str], cwd: Path) -> str:
        if list(args[:2]) == ["task", "create"]:
            seq[0] += 1
            tid = f"TASK-{seq[0]}"
            title = args[2]
            status = args[args.index("-s") + 1] if "-s" in args else "To Do"
            labels = args[args.index("-l") + 1].split(",") if "-l" in args else []
            label_block = "labels:\n" + "".join(f"  - {lab}\n" for lab in labels) if labels else ""
            (tasks_dir / f"task-{seq[0]} - created.md").write_text(
                f"---\nid: {tid}\ntitle: {title}\nstatus: {status}\n{label_block}---\n",
                encoding="utf-8",
            )
            return f"Created task {tid}\n"
        return "ok\n"

    return BacklogMdProvider(tmp_dir, rules=status_rule, command=fake_backlog)


CASE = TaskProviderContractCase(
    name="backlog-md",
    make_provider=_make_backlog_md,
    ready_task_id="TASK-1",
    uses_status_rule=True,
    has_from_workflow=True,
)


@pytest.mark.parametrize("check", TASK_PROVIDER_CONTRACT_CHECKS, ids=lambda check: check.__name__)
def test_backlog_md_meets_the_task_provider_contract(check: Any, tmp_path: Path) -> None:
    check(CASE, tmp_path)


def test_check_task_provider_contract_runs_every_check(tmp_path: Path) -> None:
    check_task_provider_contract(CASE, tmp_path)
