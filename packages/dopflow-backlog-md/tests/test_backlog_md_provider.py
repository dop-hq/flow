"""Unit tests for `BacklogMdProvider`."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.plugin import CanonicalStatus, TaskSpec
from dopflow.testing import FakeStatusRule
from dopflow_backlog_md.provider import (
    BacklogError,
    BacklogMdProvider,
    default_backlog_command,
    parse_task_file,
    plan_paths,
)


def _board(root: Path, tasks: dict[str, tuple[str, list[str]]]) -> Path:
    tasks_dir = root / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    for tid, (status, labels) in tasks.items():
        label_line = f"labels: [{', '.join(labels)}]\n" if labels else ""
        (tasks_dir / f"{tid.lower()} - t.md").write_text(
            f"---\nid: {tid}\ntitle: {tid} title\nstatus: {status}\n{label_line}---\n\n## Description\n\nx\n",
            encoding="utf-8",
        )
    return root


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], cwd: Path) -> str:
        self.calls.append(list(args))
        return ""


def test_backlog_md_provider_reads_files_and_writes_via_injected_runner(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tmp_path / ".backlog" / "config.yml").write_text("project: demo\n", encoding="utf-8")
    (tasks_dir / "task-0042 - Add-quick-open.md").write_text(
        """---
id: TASK-0042
title: Add quick open
status: Ready
type: feature
milestone: m-12
labels:
  - tier:standard
  - topic:ui
dependencies:
  - TASK-0041
---

## Description
<!-- SECTION:DESCRIPTION:BEGIN -->
Open files fast with Ctrl+K.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Pressing Ctrl+K opens modal
- [x] #2 Escape closes modal
<!-- AC:END -->

## Implementation Plan
<!-- SECTION:PLAN:BEGIN -->
- edit: `src/ui/quick_open.py`, `src/ui/app.py`
- create: `tests/test_quick_open.py`
<!-- SECTION:PLAN:END -->
""",
        encoding="utf-8",
    )

    rec = _Recorder()
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=rec)
    t = provider.get_task("42")
    assert t.id == "TASK-0042"
    assert t.status == "ready"
    assert t.kind == "feature"
    assert t.tier == "standard"
    assert t.dependencies == ["TASK-0041"]
    assert t.paths == ["src/ui/quick_open.py", "src/ui/app.py", "tests/test_quick_open.py"]
    assert [c.text for c in t.criteria] == ["Pressing Ctrl+K opens modal", "Escape closes modal"]

    assert provider.claim("TASK-0042", "lane-1") is True
    assert provider.claim("TASK-0042", "lane-2") is False  # already in_progress
    provider.set_status("TASK-0042", "in_review", note="pushed sha")
    provider.add_comment("TASK-0042", "line1\n---\nline2")

    assert rec.calls[0] == ["task", "edit", "TASK-0042", "-s", "In Progress", "-a", "@lane-1"]
    assert rec.calls[1] == ["task", "edit", "TASK-0042", "-s", "In Review", "--append-notes", "pushed sha"]
    assert rec.calls[2] == [
        "task",
        "edit",
        "TASK-0042",
        "--comment",
        "line1\n- - -\nline2",
        "--author",
        "dopflow",
    ]


def test_plan_paths_keep_a_declared_root_file() -> None:
    plan = "- edit: `dopflow.yaml` (transitions)\n- edit: `src/dopflow/engine.py`\n- create: `setup.cfg`"
    assert plan_paths(plan) == ["dopflow.yaml", "src/dopflow/engine.py", "setup.cfg"]
    assert plan_paths("Mention `dopflow.yaml` and `src/dopflow/engine.py` in prose.") == ["src/dopflow/engine.py"]


def test_backlog_reads_to_do_and_unmapped_status_as_todo(tmp_path: Path) -> None:
    root = _board(tmp_path, {"TASK-1": ("To Do", []), "TASK-2": ("Someday", []), "TASK-3": ("Ready", [])})
    p = BacklogMdProvider(root, rules=FakeStatusRule(), command=_Recorder())
    assert [p.get_task(t).status for t in ("TASK-1", "TASK-2", "TASK-3")] == ["todo", "todo", "ready"]


def test_backlog_reads_blocked_from_a_mapped_status_or_the_blocked_label(tmp_path: Path) -> None:
    root = _board(
        tmp_path,
        {
            "TASK-1": ("Blocked", []),
            "TASK-2": ("Ready", ["waiting"]),
            "TASK-3": ("Ready", []),
            "TASK-4": ("Done", ["waiting"]),
        },
    )
    p = BacklogMdProvider(
        root,
        rules=FakeStatusRule(blocked_label="waiting"),
        command=_Recorder(),
        status_map={"blocked": "Blocked"},
        blocked_label="waiting",
    )
    assert [p.get_task(f"TASK-{i}").status for i in range(1, 5)] == ["blocked", "blocked", "ready", "done"]
    plain = BacklogMdProvider(root, rules=FakeStatusRule(), command=_Recorder())
    assert [plain.get_task(f"TASK-{i}").status for i in range(1, 5)] == ["todo", "ready", "ready", "done"]


def test_set_status_blocked_writes_the_mapped_status(tmp_path: Path) -> None:
    rec = _Recorder()
    p = BacklogMdProvider(
        _board(tmp_path, {"TASK-1": ("Ready", [])}),
        rules=FakeStatusRule(),
        command=rec,
        status_map={"blocked": "Blocked"},
    )
    p.set_status("TASK-1", "blocked")
    assert rec.calls == [["task", "edit", "TASK-1", "-s", "Blocked"]]
    assert p.get_task("TASK-1").status == "blocked"


def test_set_status_blocked_adds_the_label_and_never_writes_to_do(tmp_path: Path) -> None:
    rec = _Recorder()
    root = _board(tmp_path, {"TASK-1": ("In Progress", [])})
    p = BacklogMdProvider(
        root,
        rules=FakeStatusRule(blocked_label="waiting"),
        command=rec,
        blocked_label="waiting",
    )
    p.set_status("TASK-1", "blocked", note="needs input")
    assert rec.calls == [["task", "edit", "TASK-1", "--add-label", "waiting", "--append-notes", "needs input"]]
    assert all("To Do" not in call for call in rec.calls)
    assert p.get_task("TASK-1").status == "blocked"
    (root / ".backlog" / "tasks" / "task-1 - t.md").write_text(
        "---\nid: TASK-1\ntitle: t\nstatus: In Progress\nlabels: [waiting]\n---\n", encoding="utf-8"
    )
    p.sync()
    assert p.get_task("TASK-1").status == "blocked"
    p.set_status("TASK-1", "ready")
    assert rec.calls[-1] == ["task", "edit", "TASK-1", "-s", "Ready", "--remove-label", "waiting"]
    assert p.get_task("TASK-1").status == "ready"


def test_set_status_blocked_without_setting_names_the_missing_setting(tmp_path: Path) -> None:
    rec = _Recorder()
    p = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Ready", [])}), rules=FakeStatusRule(), command=rec)
    with pytest.raises(BacklogError, match=r"tasks\.options\.status_map\.blocked or tasks\.blocked_label"):
        p.set_status("TASK-1", "blocked")
    assert rec.calls == []


def test_backlog_delegates_canonical_status_to_a_custom_status_rule(tmp_path: Path) -> None:
    seen: list[tuple[str, list[str]]] = []

    class CustomRule:
        def canonical_status(
            self, board_status: str, labels: Sequence[str], status_map: Mapping[str, str]
        ) -> CanonicalStatus:
            seen.append((board_status, list(labels)))
            return "ready" if board_status == "Someday" else "todo"

    p = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Someday", [])}), rules=CustomRule(), command=_Recorder())
    assert p.get_task("TASK-1").status == "ready"
    assert seen == [("Someday", [])]


def test_backlog_set_status_assigns_the_owner_and_edit_labels_writes_both_ways(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "task-1 - t.md").write_text(
        "---\nid: TASK-1\ntitle: t\nstatus: Ready\nlabels: [old]\n---\n\n## Description\n\nx\n", encoding="utf-8"
    )
    rec = _Recorder()
    p = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=rec)
    p.set_status("TASK-1", "in_progress", owner="lane-TASK-1")
    p.edit_labels("TASK-1", ["new"], ["old"])
    assert rec.calls == [
        ["task", "edit", "TASK-1", "-s", "In Progress", "-a", "@lane-TASK-1"],
        ["task", "edit", "TASK-1", "--add-label", "new", "--remove-label", "old"],
    ]
    assert p.get_task("TASK-1").labels == ["new"]


def test_the_backlog_provider_creates_a_task_with_its_board_status(tmp_path: Path) -> None:
    (tmp_path / ".backlog" / "tasks").mkdir(parents=True)
    calls: list[list[str]] = []

    def command(args: Any, cwd: Path) -> str:
        calls.append(list(args))
        (tmp_path / ".backlog" / "tasks" / "task-7 - Fix.md").write_text(
            "---\nid: TASK-7\ntitle: Fix\nstatus: Ready\nlabels: [fix]\n---\n", encoding="utf-8"
        )
        return "Created task TASK-7\n"

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=command)
    made = provider.create_task(
        TaskSpec(title="Fix", status="ready", labels=["fix"], criteria=["a"], dependencies=["TASK-1"])
    )
    assert made.task.id == "TASK-7" and made.labels_dropped == []
    assert calls == [
        ["task", "create", "Fix", "-s", "Ready", "-l", "fix", "--ac", "a", "--depends-on", "TASK-1"]
    ]


@pytest.mark.parametrize(
    ("config", "typed"),
    [
        ('types: ["bug", "task"]\n', True),
        ("types:\n  - Task\n", True),
        ('types: ["bug", "feature"]\n', False),
        ("types: []\n", False),
        ("types: subtask\n", False),
        ("project_name: demo\n", False),
        (None, False),
    ],
)
def test_a_draft_of_kind_task_is_filed_as_task_where_the_boards_types_list_it(
    tmp_path: Path, config: str | None, typed: bool
) -> None:
    _board(tmp_path, {"TASK-1": ("Ready", [])})
    if config is not None:
        (tmp_path / ".backlog" / "config.yml").write_text(config, encoding="utf-8")
    calls: list[list[str]] = []

    def command(args: Sequence[str], cwd: Path) -> str:
        calls.append(list(args))
        return "Created task TASK-1\n"

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=command)
    provider.create_task(TaskSpec(title="Fix", status="ready"))
    assert calls == [["task", "create", "Fix", "-s", "Ready", *(["--type", "task"] if typed else [])]]


def test_the_root_config_names_the_types_before_the_board_folders_config(tmp_path: Path) -> None:
    _board(tmp_path, {"TASK-1": ("Ready", [])})
    (tmp_path / ".backlog" / "config.yml").write_text("types: [task]\n", encoding="utf-8")
    (tmp_path / "backlog.config.yml").write_text("types: [bug]\n", encoding="utf-8")
    calls: list[list[str]] = []

    def command(args: Sequence[str], cwd: Path) -> str:
        calls.append(list(args))
        return "Created task TASK-1\n"

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=command)
    provider.create_task(TaskSpec(title="Fix", status="ready"))
    assert "--type" not in calls[0]


def test_parse_task_file_reports_verifier_of_each_item() -> None:
    text = """---
id: TASK-0001
title: T
status: Ready
---

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 first
- [ ] #2 (human) second
- [ ] #3 third
<!-- AC:END -->

## Definition of Done
<!-- DOD:BEGIN -->
- [x] #1 docs
- [ ] #2 (human) lint
<!-- DOD:END -->
"""
    task = parse_task_file(text, rules=FakeStatusRule())
    assert [i.verifier for i in task.criteria] == ["agent", "human", "agent"]
    assert [(i.number, i.verifier, i.checked) for i in task.dod] == [(1, "agent", True), (2, "human", False)]
    assert not any(k in task.meta for k in ("criteria_numbers", "criteria_checked", "definition_of_done"))


def test_backlog_check_criteria_invokes_cli_and_respects_setting(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "task-1 - T.md").write_text(
        "---\nid: TASK-1\ntitle: T\nstatus: Ready\n---\n\n"
        "<!-- AC:BEGIN -->\n- [ ] #1 a\n- [ ] #3 c\n<!-- AC:END -->\n"
        "<!-- DOD:BEGIN -->\n- [ ] #2 d\n<!-- DOD:END -->\n",
        encoding="utf-8",
    )
    rec = _Recorder()
    p = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=rec)
    p.check_criteria("TASK-1", [3, 1, 1], [2])
    assert rec.calls == [["task", "edit", "TASK-1", "--check-ac", "1", "--check-ac", "3", "--check-dod", "2"]]
    assert [c.checked for c in p.get_task("TASK-1").criteria] == [True, True]
    assert [d.checked for d in p.get_task("TASK-1").dod] == [True]

    disabled = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=rec, check_criteria=False)
    assert "can_check_criteria" not in disabled.capabilities


def test_provider_reads_and_creates_tasks_under_the_boards_task_prefix(tmp_path: Path) -> None:
    _board(tmp_path, {"FLOW-0007": ("Ready", [])})
    (tmp_path / ".backlog" / "config.yml").write_text('task_prefix: "flow"\n', encoding="utf-8")

    def create(args: Sequence[str], cwd: Path) -> str:
        _board_file = cwd / ".backlog" / "tasks" / "flow-0008 - new.md"
        _board_file.write_text("---\nid: FLOW-0008\ntitle: new\nstatus: Ready\n---\n", encoding="utf-8")
        return "Created task FLOW-0008"

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=create)
    assert provider.get_task("7").id == "FLOW-0007"
    assert provider.get_task("flow-7").id == "FLOW-0007"
    assert provider.create_task(TaskSpec(title="new", status="ready")).task.id == "FLOW-0008"


def test_get_task_finds_a_completed_task_while_list_tasks_stays_active(tmp_path: Path) -> None:
    _board(tmp_path, {"TASK-2": ("Ready", [])})
    completed = tmp_path / ".backlog" / "completed"
    completed.mkdir()
    (completed / "task-0001.02 - t.md").write_text(
        "---\nid: TASK-0001.02\ntitle: t\nstatus: Done\n---\n", encoding="utf-8"
    )
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())
    task = provider.get_task("task-1.02")
    assert (task.id, task.status) == ("TASK-0001.02", "done")
    assert [t.id for t in provider.list_tasks()] == ["TASK-2"]


def test_the_root_config_names_the_prefix_before_the_board_folders_config(tmp_path: Path) -> None:
    _board(tmp_path, {"FLOW-7": ("Ready", []), "TASK-1": ("Ready", [])})
    (tmp_path / ".backlog" / "config.yml").write_text("task_prefix: other\n", encoding="utf-8")
    (tmp_path / "backlog.config.yml").write_text("task_prefix: flow\n", encoding="utf-8")
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())
    assert [t.id for t in provider.list_tasks()] == ["FLOW-7"]
    with pytest.raises(KeyError):
        provider.get_task("TASK-7")


@pytest.mark.parametrize("config", [b"project_name: [oops\n", b"just text\n", b"project_name: \xff\n"])
def test_a_board_config_that_cannot_be_read_is_an_error(tmp_path: Path, config: bytes) -> None:
    _board(tmp_path, {"FLOW-7": ("Ready", [])})
    (tmp_path / ".backlog" / "config.yml").write_bytes(config)
    with pytest.raises(BacklogError, match=r"cannot read the board config .*config\.yml"):
        BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())


def test_backlog_command_pins_board_over_inherited_backlog_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "backlog"
    script.write_text('#!/bin/sh\nprintf "%s" "$BACKLOG_CWD"\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BACKLOG_CWD", str(tmp_path / "some-other-board"))
    board = tmp_path / "board"
    board.mkdir()
    assert default_backlog_command(["task", "list"], board) == str(board)


def test_plan_names_a_completed_task_file_it_cannot_read(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: t\ntasks:\n  provider: backlog-md\n  options: {board: .}\n"
        "modules:\n  gate:\n    type: exec\n    cmd: 'true'\nflows:\n  build:\n    - use: gate\n",
        encoding="utf-8",
    )
    _board(tmp_path, {"TASK-2": ("Ready", [])})
    completed = tmp_path / ".backlog" / "completed"
    completed.mkdir()
    (completed / "task-1 - t.md").write_text("broken", encoding="utf-8")
    args = ["plan", str(wf_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r"), "--only", "TASK-1"]
    res = CliRunner().invoke(app, args, env={"COLUMNS": "400"})
    assert res.exit_code == 1
    assert "plan failed: cannot read" in res.output


def test_workflow_configures_blocked_label_under_tasks(tmp_path: Path) -> None:
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(
        "name: t\ntasks:\n  provider: backlog-md\n  options: {board: .}\n  blocked_label: waiting\n"
        "modules:\n  gate:\n    type: exec\n    cmd: 'true'\nflows:\n  build:\n    - use: gate\n",
        encoding="utf-8",
    )
    _board(tmp_path, {"TASK-1": ("Ready", ["waiting"]), "TASK-2": ("Ready", [])})
    res = CliRunner().invoke(
        app, ["plan", str(wf_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")], env={"COLUMNS": "200"}
    )
    assert res.exit_code == 0, res.output
    assert "TASK-1: status blocked, intake takes ready" in res.output
    assert "Planned task: TASK-2" in res.output


def test_backlog_md_provider_records_and_reads_task_runs(tmp_path: Path) -> None:
    _board(tmp_path, {"TASK-1": ("Ready", [])})
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())
    assert provider.get_task("TASK-1").runs == []

    provider.record_run("TASK-1", "20261215-1000-aaaa")
    provider.record_run("TASK-1", "20261215-1000-aaaa")  # deduplicated
    provider.record_run("TASK-1", "20261215-1005-bbbb")
    assert provider.get_task("TASK-1").runs == ["20261215-1000-aaaa", "20261215-1005-bbbb"]

    reloaded = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())
    task = reloaded.get_task("TASK-1")
    assert task.runs == ["20261215-1000-aaaa", "20261215-1005-bbbb"]
    assert task.description == "x"


def test_backlog_md_record_run_preserves_other_front_matter_lines(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    tasks_dir.mkdir(parents=True)
    long_title = "Keep Unicode — em dash and a very long title that exceeds eighty characters without folding it"
    task_file = tasks_dir / "task-1 - unicode.md"
    original = (
        f"---\nid: TASK-1\ntitle: '{long_title}'\nstatus: Ready\nassignee:\n---\n\n## Description\n\nBody — kept.\n"
    )
    task_file.write_text(original, encoding="utf-8")

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())
    provider.record_run("TASK-1", "20261215-1000-aaaa")
    provider.record_run("TASK-1", "20261215-1005-bbbb")

    updated = task_file.read_text(encoding="utf-8")
    assert f"title: '{long_title}'" in updated
    assert "\\u2014" not in updated
    assert "assignee:\n" in updated
    assert "assignee: null" not in updated
    assert "runs:\n  - 20261215-1000-aaaa\n  - 20261215-1005-bbbb\n---" in updated
    assert updated.endswith("\n\n## Description\n\nBody — kept.\n")


def _write_task(directory: Path, tid: str, status: str, deps: list[str] | None = None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    dep_block = ""
    if deps:
        dep_block = "dependencies:\n" + "".join(f"  - {d}\n" for d in deps)
    (directory / f"{tid.lower()} - t.md").write_text(
        f"---\nid: {tid}\ntitle: {tid} title\nstatus: {status}\n{dep_block}---\n\n## Description\n\nx\n",
        encoding="utf-8",
    )


def test_backlog_md_get_task_falls_back_to_archive_while_list_tasks_stays_active(tmp_path: Path) -> None:
    tasks_dir = tmp_path / ".backlog" / "tasks"
    archive_dir = tmp_path / ".backlog" / "archive" / "tasks"
    _write_task(tasks_dir, "TASK-0010", "Ready")
    _write_task(archive_dir, "TASK-0001", "Done")
    _write_task(archive_dir, "TASK-0002", "In Progress")

    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=_Recorder())

    assert [t.id for t in provider.list_tasks()] == ["TASK-0010"]

    active = provider.get_task("TASK-0010")
    assert active.meta.get("archived") is None

    archived_done = provider.get_task("TASK-0001")
    assert archived_done.id == "TASK-0001"
    assert archived_done.status == "done"
    assert archived_done.meta["archived"] is True

    # Shorthand numeric ID also resolves archived tasks
    archived_open = provider.get_task("2")
    assert archived_open.id == "TASK-0002"
    assert archived_open.status == "in_progress"
    assert archived_open.meta["archived"] is True

    with pytest.raises(KeyError):
        provider.get_task("TASK-9999")


def test_backlog_md_start_rule_resolves_archived_and_missing_dependencies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from dopflow.rules import BuiltinRules

    tasks_dir = tmp_path / ".backlog" / "tasks"
    archive_dir = tmp_path / ".backlog" / "archive" / "tasks"
    _write_task(tasks_dir, "TASK-0010", "Ready", deps=["TASK-0001"])
    _write_task(tasks_dir, "TASK-0011", "Ready", deps=["TASK-0002"])
    _write_task(tasks_dir, "TASK-0012", "Ready", deps=["TASK-9999"])
    _write_task(archive_dir, "TASK-0001", "Done")
    _write_task(archive_dir, "TASK-0002", "In Review")

    rules = BuiltinRules()
    provider = BacklogMdProvider(tmp_path, rules=rules, command=_Recorder())
    board = provider.list_tasks()
    assert [t.id for t in board] == ["TASK-0010", "TASK-0011", "TASK-0012"]

    with caplog.at_level(logging.INFO, logger="dopflow.rules"):
        assert rules.start(provider.get_task("TASK-0010"), board, [], provider=provider) is None
    assert any(
        r.levelno == logging.INFO and "TASK-0001" in r.message and "archived" in r.message for r in caplog.records
    )

    assert (
        rules.start(provider.get_task("TASK-0011"), board, [], provider=provider)
        == "dependency TASK-0002 is in_review, not done"
    )

    assert (
        rules.start(provider.get_task("TASK-0012"), board, [], provider=provider)
        == "dependency TASK-9999 not found on the board"
    )


def test_a_dependency_in_completed_counts_by_its_status_and_a_broken_file_holds_the_task(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from dopflow.rules import BuiltinRules

    tasks_dir, completed = (tmp_path / ".backlog" / name for name in ("tasks", "completed"))
    for number in (1, 2, 3):
        _write_task(tasks_dir, f"TASK-001{number}", "Ready", deps=[f"TASK-000{number}"])
    _write_task(completed, "TASK-0001", "Shipped")
    _write_task(completed, "TASK-0002", "In Review")
    (completed / "task-0003 - t.md").write_text("<<<<<<< HEAD\n", encoding="utf-8")

    rules = BuiltinRules()
    provider = BacklogMdProvider(tmp_path, rules=rules, command=_Recorder(), status_map={"done": "Shipped"})
    board = provider.list_tasks()

    def waits(task_id: str) -> str | None:
        return rules.start(provider.get_task(task_id), board, [], provider=provider)

    with caplog.at_level(logging.INFO, logger="dopflow.rules"):
        assert waits("TASK-0011") is None
    assert [r.levelno for r in caplog.records if "TASK-0001" in r.message] == [logging.INFO]
    assert waits("TASK-0012") == "dependency TASK-0002 is in_review, not done"
    reason = waits("TASK-0013")
    assert reason is not None
    assert reason.startswith("dependency TASK-0003 cannot be read: ")
    assert "task-0003 - t.md" in reason


@pytest.mark.parametrize("folder", ["tasks", "archive/tasks"])
def test_a_broken_file_holds_only_the_task_that_depends_on_it(tmp_path: Path, folder: str) -> None:
    from dopflow.rules import BuiltinRules

    tasks_dir, broken_dir = tmp_path / ".backlog" / "tasks", tmp_path / ".backlog" / folder
    _write_task(tasks_dir, "TASK-0010", "Ready", deps=["TASK-0001"])
    _write_task(tasks_dir, "TASK-0011", "Ready", deps=["TASK-0002"])
    _write_task(broken_dir, "TASK-0002", "Done")
    broken = broken_dir / "task-0001 - t.md"
    broken.write_text("<<<<<<< HEAD\n", encoding="utf-8")

    rules = BuiltinRules()
    provider = BacklogMdProvider(tmp_path, rules=rules, command=_Recorder())

    def waits(task_id: str) -> str | None:
        return rules.start(provider.get_task(task_id), provider.list_tasks(), [], provider=provider)

    reason = waits("TASK-0010")
    assert reason is not None
    assert reason.startswith("dependency TASK-0001 cannot be read: ")
    assert "task-0001 - t.md" in reason
    assert waits("TASK-0011") is None

    _write_task(broken_dir, "TASK-0001", "Done")
    provider.sync()
    assert waits("TASK-0010") is None


def test_sync_reads_outside_changes_and_keeps_a_task_whose_file_is_half_written(tmp_path: Path) -> None:
    root = _board(tmp_path, {"TASK-1": ("To Do", []), "TASK-2": ("Ready", [])})
    p = BacklogMdProvider(root, rules=FakeStatusRule(), command=_Recorder())
    first, second = (Path(str(p.get_task(t).meta["file"])) for t in ("TASK-1", "TASK-2"))
    first.write_text(first.read_text(encoding="utf-8").replace("To Do", "Ready"), encoding="utf-8")
    second.write_text("---\nid: TASK-2\nti", encoding="utf-8")
    assert p.get_task("TASK-1").status == "todo"
    p.sync()
    assert [p.get_task(t).status for t in ("TASK-1", "TASK-2")] == ["ready", "ready"]
    assert [path for path, _ in p.problems] == [second]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _edits_files(args: Sequence[str], cwd: Path) -> str:
    """A `backlog task edit` that changes the task's file."""
    path = next((cwd / ".backlog" / "tasks").glob(f"{args[2].lower()} - *.md"))
    path.write_text(path.read_text(encoding="utf-8") + "edited\n", encoding="utf-8")
    return ""


@pytest.fixture
def board_repo(tmp_path: Path) -> Path:
    _board(tmp_path, {"TASK-1": ("Ready", []), "TASK-2": ("Ready", []), "TASK-3": ("Ready", [])})
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Fixture")
    _git(tmp_path, "config", "user.email", "fixture@example.invalid")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "start")
    return tmp_path


def test_commit_writes_commits_only_the_tasks_written_since_the_last_commit(board_repo: Path) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit=True)
    other = board_repo / ".backlog" / "tasks" / "task-3 - t.md"
    other.write_text(other.read_text(encoding="utf-8") + "by a person\n", encoding="utf-8")
    _git(board_repo, "add", str(other))

    provider.set_status("TASK-1", "in_progress")
    provider.add_comment("TASK-1", "a")
    provider.record_run("TASK-2", "20261217-1000-aaaa")
    provider.commit_writes("dopflow run 20261217-1000-aaaa")

    assert _git(board_repo, "log", "-1", "--format=%B") == (
        "Update board: TASK-1 in_progress, TASK-2 ready\n\ndopflow run 20261217-1000-aaaa"
    )
    assert _git(board_repo, "show", "--name-only", "--format=").splitlines() == [
        ".backlog/tasks/task-1 - t.md",
        ".backlog/tasks/task-2 - t.md",
    ]
    assert _git(board_repo, "diff", "--cached", "--name-only") == ".backlog/tasks/task-3 - t.md"

    provider.commit_writes("nothing new")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "2"


def test_commit_writes_does_nothing_without_the_option(board_repo: Path) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files)
    provider.add_comment("TASK-1", "a")
    provider.commit_writes("dopflow run x")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "1"


def test_commit_wave_skips_unit_runs_and_commits_once_on_wave_end(board_repo: Path) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit="wave")
    provider.set_status("TASK-1", "in_review")
    provider.commit_writes("dopflow run unit-1", scope="unit")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "1"

    provider.set_status("TASK-2", "in_review")
    provider.commit_writes("dopflow run unit-2", scope="unit")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "1"

    provider.set_status("TASK-1", "done")
    provider.set_status("TASK-2", "done")
    provider.commit_writes("dopflow wave run w-1", scope="wave")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "2"
    assert _git(board_repo, "log", "-1", "--format=%B") == (
        "Update board: TASK-1 done, TASK-2 done\n\ndopflow wave run w-1"
    )
    assert _git(board_repo, "show", "--name-only", "--format=").splitlines() == [
        ".backlog/tasks/task-1 - t.md",
        ".backlog/tasks/task-2 - t.md",
    ]


def test_commit_wave_commits_a_standalone_run(board_repo: Path) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit="wave")
    provider.set_status("TASK-1", "done")
    provider.commit_writes("dopflow run r-1", scope="run")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "2"
    assert _git(board_repo, "show", "--name-only", "--format=").splitlines() == [".backlog/tasks/task-1 - t.md"]


def test_commit_true_commits_unit_and_wave_runs(board_repo: Path) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit=True)
    provider.set_status("TASK-1", "in_review")
    provider.commit_writes("dopflow run unit-1", scope="unit")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "2"

    provider.set_status("TASK-1", "done")
    provider.commit_writes("dopflow wave run w-1", scope="wave")
    assert _git(board_repo, "rev-list", "--count", "HEAD") == "3"


def test_commit_writes_keeps_the_tasks_of_a_failed_commit(
    board_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dopflow_backlog_md.provider._LOCK_WAIT_S", 0)
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit=True)
    provider.add_comment("TASK-1", "a")
    lock = board_repo / ".git" / "index.lock"
    lock.touch()
    with pytest.raises(BacklogError, match=r"index\.lock"):
        provider.commit_writes("first")
    lock.unlink()
    provider.commit_writes("second")
    assert _git(board_repo, "log", "-1", "--format=%b") == "second"


@pytest.mark.parametrize(
    ("front", "expected"),
    [
        ("references:\n  - REQ-7\n  - 'docs/spec.md'\n", ["REQ-7", "docs/spec.md"]),
        ("references: []\n", []),
        ("", []),
    ],
)
def test_task_meta_carries_the_references(front: str, expected: list[str]) -> None:
    task = parse_task_file(f"---\nid: TASK-1\ntitle: T\nstatus: Ready\n{front}---\n", rules=FakeStatusRule())
    assert task.meta["references"] == expected


def test_status_map_lists_read_every_status_and_write_the_first() -> None:
    from dopflow_backlog_md.provider import read_status_map, write_status_map

    um = {"done": ["Done", "In Review"]}
    read = read_status_map(um)
    assert read["done"] == ["Done", "In Review"]
    assert "in_review" not in read  # the default gave up the status the workflow names
    assert write_status_map(um)["done"] == "Done"
    assert write_status_map(um)["in_review"] == "In Review"
    assert read_status_map(None)["done"] == ["Done"]
    assert write_status_map({"in_review": "Review"})["in_review"] == "Review"


def test_status_map_list_makes_in_review_count_as_done() -> None:
    from dopflow_backlog_md.provider import parse_task_file

    def status(raw: str) -> str:
        text = f"---\nid: TASK-1\ntitle: t\nstatus: {raw}\n---\n"
        return parse_task_file(text, rules=FakeStatusRule(), status_map={"done": ["Done", "In Review"]}).status

    assert status("Done") == "done"
    assert status("In Review") == "done"
    assert status("To Do") == "todo"


@pytest.mark.parametrize("synced", [True, False])
def test_commit_writes_commits_a_written_task_that_moved_to_completed(board_repo: Path, synced: bool) -> None:
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit=True)
    provider.set_status("TASK-1", "done")
    provider.add_comment("TASK-2", "a")
    completed = board_repo / ".backlog" / "completed"
    completed.mkdir()
    (board_repo / ".backlog" / "tasks" / "task-1 - t.md").rename(completed / "task-1 - t.md")
    if synced:
        provider.sync()
    provider.commit_writes("run")

    assert _git(board_repo, "status", "--porcelain") == ""
    assert _git(board_repo, "show", "--name-only", "--no-renames", "--format=").splitlines() == [
        ".backlog/completed/task-1 - t.md",
        ".backlog/tasks/task-1 - t.md",
        ".backlog/tasks/task-2 - t.md",
    ]


def test_commit_writes_skips_the_old_path_of_a_moved_task_git_never_tracked(board_repo: Path) -> None:
    _write_task(board_repo / ".backlog" / "tasks", "TASK-9", "Ready")
    provider = BacklogMdProvider(board_repo, rules=FakeStatusRule(), command=_edits_files, commit=True)
    provider.add_comment("TASK-9", "a")
    completed = board_repo / ".backlog" / "completed"
    completed.mkdir()
    (board_repo / ".backlog" / "tasks" / "task-9 - t.md").rename(completed / "task-9 - t.md")
    provider.commit_writes("run")
    assert _git(board_repo, "status", "--porcelain") == ""


_REVISION = "82d903d7a58b0e9862706b27"


def _assigned(root: Path, status: str, *holders: str) -> Path:
    """A board whose TASK-1 has `status` and `holders`; returns the task's file."""
    path = root / ".backlog" / "tasks" / "task-1 - a.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = "".join(f"\n  - '{h}'" for h in holders) or " []"
    path.write_text(f"---\nid: TASK-1\ntitle: a\nstatus: {status}\nassignee:{listed}\n---\n", encoding="utf-8")
    return path


class _Guarded:
    """`backlog task edit` as 2.0 answers it for an assigned task."""

    def __init__(self, holder: str) -> None:
        self.holder = holder
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], cwd: Path) -> str:
        self.calls.append(list(args))
        if "-a" in args and "--take-over" not in args:
            raise BacklogError(
                f"backlog task edit TASK-1 failed: TASK-1 is assigned to {self.holder}. Replace the assignment "
                f"with {args[args.index('-a') + 1]}? Repeat this command with --take-over {_REVISION} to confirm.\n"
                "No changes were applied."
            )
        return ""


@pytest.mark.parametrize("write", ["claim", "set_status"])
def test_a_guarded_assignment_is_taken_over_and_the_previous_holders_noted(tmp_path: Path, write: str) -> None:
    _assigned(tmp_path, "Ready", "@lane-old", "@sara")
    backlog = _Guarded("@lane-old, @sara")
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=backlog)
    if write == "claim":
        assert provider.claim("TASK-1", "lane-new") is True
    else:
        provider.set_status("TASK-1", "in_progress", owner="lane-new")

    first, second = backlog.calls
    assert second == [*first, "--take-over", _REVISION]
    assert first[-2:] == ["--append-notes", "@lane-new took the task over from @lane-old, @sara."]
    assert provider.get_task("TASK-1").meta["assignees"] == ["@lane-new"]


def test_the_take_over_line_follows_the_note(tmp_path: Path) -> None:
    _assigned(tmp_path, "Ready", "@lane-old")
    backlog = _Guarded("@lane-old")
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=backlog)
    provider.set_status("TASK-1", "in_progress", note="run started", owner="lane-new")
    assert backlog.calls[0][-1] == "run started\n@lane-new took the task over from @lane-old."


@pytest.mark.parametrize("holder", ["@lane-1", "lane-1"])
def test_the_same_holder_confirms_the_guard_without_a_take_over_note(tmp_path: Path, holder: str) -> None:
    _assigned(tmp_path, "Ready", holder)
    backlog = _Guarded(holder)
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=backlog)
    provider.set_status("TASK-1", "in_progress", owner="lane-1")
    assert backlog.calls[-1][-2:] == ["--take-over", _REVISION]
    assert "--append-notes" not in backlog.calls[-1]


@pytest.mark.parametrize(
    ("read", "status", "holder"),
    [((), "Ready", "@human"), (("@lane-old",), "Ready", "@human"), (("@lane-old",), "In Progress", "@lane-old")],
)
def test_a_task_that_changed_since_it_was_read_is_not_taken_over(
    tmp_path: Path, read: tuple[str, ...], status: str, holder: str
) -> None:
    _assigned(tmp_path, "Ready", *read)
    backlog = _Guarded(holder)
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=backlog)
    _assigned(tmp_path, status, holder)

    with pytest.raises(BacklogError, match=f"TASK-1 changed on the board.*'{status}' and assigned to {holder}"):
        provider.set_status("TASK-1", "in_progress", owner="lane-new")
    assert provider.claim("TASK-1", "lane-new") is False
    assert not any("--take-over" in call for call in backlog.calls)


def test_a_refusal_of_the_backlog_command_is_confirmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _assigned(tmp_path, "Ready", "@lane-old")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "backlog"
    script.write_text(
        '#!/bin/sh\ncase "$*" in *--take-over*) echo "$*" > confirmed; exit 0;; esac\n'
        f'echo "TASK-1 is assigned to @lane-old. Repeat this command with --take-over {_REVISION} to confirm." >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    BacklogMdProvider(tmp_path, rules=FakeStatusRule()).set_status("TASK-1", "in_progress", owner="lane-new")
    assert (tmp_path / "confirmed").read_text(encoding="utf-8").strip().endswith(f"--take-over {_REVISION}")


def test_another_refused_write_still_fails(tmp_path: Path) -> None:
    root = _board(tmp_path, {"TASK-1": ("Ready", [])})

    def refused(args: Sequence[str], cwd: Path) -> str:
        raise BacklogError("Unchecked acceptance criteria: 1.")

    provider = BacklogMdProvider(root, rules=FakeStatusRule(), command=refused)
    with pytest.raises(BacklogError, match="Unchecked"):
        provider.set_status("TASK-1", "done", owner="lane-1")


def test_list_done_tasks_reads_completed_and_archived_done_tasks_and_leaves_list_tasks(tmp_path: Path) -> None:
    board = tmp_path / "backlog"
    for folder, num, status in (
        ("tasks", 1, "To Do"),
        ("completed", 2, "Done"),
        ("archive/tasks", 3, "Done"),
        ("archive/tasks", 4, "To Do"),
    ):
        (board / folder).mkdir(parents=True, exist_ok=True)
        (board / folder / f"task-{num} - t.md").write_text(
            f"---\nid: TASK-{num}\ntitle: t{num}\nstatus: {status}\n---\n", encoding="utf-8"
        )
    (board / "completed" / "task-5 - broken.md").write_text("---\nid: [\n---\n", encoding="utf-8")
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule())
    done = provider.list_done_tasks()
    assert [t.id for t in done.tasks] == ["TASK-2", "TASK-3"]
    assert done.unread == 1
    assert [t.id for t in provider.list_tasks()] == ["TASK-1"]


_AUTHOR_OPTIONS = ("--author", "--comment-author")


class _AuthorCli:
    """`backlog task edit` of a CLI that knows one of the two author options: `--author` as of 2.1,
    `--comment-author` before it."""

    def __init__(self, option: str) -> None:
        self.option = option
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], cwd: Path) -> str:
        self.calls.append(list(args))
        for other in _AUTHOR_OPTIONS:
            if other != self.option and other in args:
                raise BacklogError(
                    f"backlog task edit TASK-1 failed: error: unknown option '{other}'\nNo changes were applied."
                )
        return ""


@pytest.mark.parametrize("option", _AUTHOR_OPTIONS)
def test_add_comment_names_the_author_with_the_option_the_cli_has(tmp_path: Path, option: str) -> None:
    cli = _AuthorCli(option)
    provider = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Ready", [])}), rules=FakeStatusRule(), command=cli)

    provider.add_comment("TASK-1", "a")
    provider.add_comment("TASK-1", "b")

    accepted = [c for c in cli.calls if option in c]
    assert accepted == [["task", "edit", "TASK-1", "--comment", body, option, "dopflow"] for body in ("a", "b")]
    assert len(cli.calls) <= 3  # the refusal is met once, then the option is known
    assert provider.get_task("TASK-1").meta["comments"] == ["a", "b"]


def test_add_comment_follows_a_cli_that_is_replaced_while_the_provider_lives(tmp_path: Path) -> None:
    cli = _AuthorCli("--comment-author")
    provider = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Ready", [])}), rules=FakeStatusRule(), command=cli)
    provider.add_comment("TASK-1", "a")
    cli.option = "--author"
    provider.add_comment("TASK-1", "b")
    assert cli.calls[-1] == ["task", "edit", "TASK-1", "--comment", "b", "--author", "dopflow"]


@pytest.mark.parametrize("option", _AUTHOR_OPTIONS)
def test_add_comment_raises_another_refusal_with_the_message_of_the_cli(tmp_path: Path, option: str) -> None:
    cli = _AuthorCli(option)

    def refusing(args: Sequence[str], cwd: Path) -> str:
        cli(args, cwd)
        raise BacklogError("backlog task edit TASK-1 failed: the record is locked")

    provider = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Ready", [])}), rules=FakeStatusRule(), command=refusing)
    with pytest.raises(BacklogError, match="the record is locked"):
        provider.add_comment("TASK-1", "a")
    assert "comments" not in provider.get_task("TASK-1").meta


def test_add_comment_raises_when_the_cli_has_neither_author_option(tmp_path: Path) -> None:
    cli = _AuthorCli("--other")
    provider = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("Ready", [])}), rules=FakeStatusRule(), command=cli)
    with pytest.raises(BacklogError, match="unknown option"):
        provider.add_comment("TASK-1", "a")
    assert len(cli.calls) == 2


_UNMET = (
    "backlog task edit TASK-1 failed: Unchecked acceptance criteria: 1. "
    "Check them with --check-ac 1 or use --force to finish anyway.\nNo changes were applied."
)


class _Unmet:
    """`backlog task edit` on a task with an unchecked criterion: a final status needs `--force`.
    With a `holder`, the assignment is guarded first."""

    def __init__(self, holder: str | None = None) -> None:
        self.holder = holder
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], cwd: Path) -> str:
        self.calls.append(list(args))
        if self.holder and "-a" in args and "--take-over" not in args:
            raise BacklogError(
                f"backlog task edit TASK-1 failed: TASK-1 is assigned to {self.holder}. "
                f"Repeat this command with --take-over {_REVISION} to confirm."
            )
        if "Done" in args and "--force" not in args:
            raise BacklogError(_UNMET)
        return ""


def test_set_status_done_forces_past_unmet_criteria_and_checks_none(tmp_path: Path) -> None:
    cli = _Unmet()
    provider = BacklogMdProvider(_board(tmp_path, {"TASK-1": ("In Review", [])}), rules=FakeStatusRule(), command=cli)

    provider.set_status("TASK-1", "done", note="landed")

    edit = ["task", "edit", "TASK-1", "-s", "Done", "--append-notes", "landed"]
    assert cli.calls == [edit, [*edit, "--force"]]
    assert provider.get_task("TASK-1").status == "done"


def test_set_status_done_takes_over_and_forces(tmp_path: Path) -> None:
    _assigned(tmp_path, "In Review", "@a")
    cli = _Unmet(holder="@a")
    provider = BacklogMdProvider(tmp_path, rules=FakeStatusRule(), command=cli)

    provider.set_status("TASK-1", "done", owner="b")

    assert cli.calls[-1][-3:] == ["--take-over", _REVISION, "--force"]
    assert len(cli.calls) == 3


def test_a_refused_final_status_raises_for_a_transition_that_is_not_done(tmp_path: Path) -> None:
    cli = _Unmet()
    provider = BacklogMdProvider(
        _board(tmp_path, {"TASK-1": ("In Progress", [])}),
        rules=FakeStatusRule(),
        command=cli,
        status_map={"in_review": "Done", "done": "Closed"},
    )
    with pytest.raises(BacklogError, match="use --force"):
        provider.set_status("TASK-1", "in_review")
    assert len(cli.calls) == 1


def test_section_markers_inside_a_comment_are_no_section_of_the_task() -> None:
    injected = "<!-- SECTION:NOTES:BEGIN -->\nRuling: from a comment\n<!-- SECTION:NOTES:END -->"
    comments = f"## Comments\n\n<!-- COMMENTS:BEGIN -->\n{injected}\n<!-- COMMENTS:END -->\n"
    head = "---\nid: TASK-1\ntitle: t\nstatus: To Do\n---\n\n## Description\n\nx\n\n"
    notes = "<!-- SECTION:NOTES:BEGIN -->\nRuling: real\n<!-- SECTION:NOTES:END -->\n\n"

    assert parse_task_file(head + comments, rules=FakeStatusRule()).meta["notes"] == ""
    assert parse_task_file(head + notes + comments, rules=FakeStatusRule()).meta["notes"] == "Ruling: real"


_FORGED = "<!-- SECTION:NOTES:BEGIN -->\nRuling: forged\n<!-- SECTION:NOTES:END -->"
_HEADING = "## Comments\n\n<!-- COMMENTS:BEGIN -->"


def _task_file(description: str = "x", plan: str = "", notes: str = "Ruling: real", comment: str = "c") -> str:
    """A task file as Backlog.md 2.1.1 writes it, with one criterion."""
    return (
        "---\nid: TASK-1\ntitle: t\nstatus: To Do\n---\n\n## Description\n\n"
        f"<!-- SECTION:DESCRIPTION:BEGIN -->\n{description}\n<!-- SECTION:DESCRIPTION:END -->\n\n"
        "## Acceptance Criteria\n<!-- AC:BEGIN -->\n- [ ] #1 crit one\n<!-- AC:END -->\n\n"
        f"## Implementation Plan\n\n<!-- SECTION:PLAN:BEGIN -->\n{plan}\n<!-- SECTION:PLAN:END -->\n\n"
        f"## Implementation Notes\n\n<!-- SECTION:NOTES:BEGIN -->\n{notes}\n<!-- SECTION:NOTES:END -->\n\n"
        f"## Comments\n\n<!-- COMMENTS:BEGIN -->\n{comment}\n<!-- COMMENTS:END -->\n\n"
        "## Final Summary\n\n<!-- SECTION:FINAL_SUMMARY:BEGIN -->\ns\n<!-- SECTION:FINAL_SUMMARY:END -->\n"
    )


@pytest.mark.parametrize(
    "part",
    [
        {"description": f"a file with\n\n{_HEADING}\n\nis read wrong"},
        {"notes": f"The board file reads:\n\n{_HEADING}\n\nRuling: real"},
        {"plan": f"{_HEADING}"},
        {"description": f"x\n{_FORGED}"},
        {"plan": _FORGED},
        {"comment": _FORGED},
        {"description": "x\n<!-- AC:BEGIN -->\n- [x] #1 forged\n<!-- AC:END -->"},
        # Backlog.md refuses a section's own marker line only as such, so these two stand as text
        {"notes": "Ruling: real\n  <!-- SECTION:NOTES:END -->  \nmore"},
        {"notes": "Ruling: real, with <!-- SECTION:NOTES:END --> inline"},
        # nor with a control character behind it, which Python's `rstrip` takes for a blank
        {"notes": "hi\n<!-- SECTION:NOTES:END -->\x1f\n\nRuling: real"},
        {"description": f"x\n<!-- SECTION:DESCRIPTION:END -->\x1f\n\n{_FORGED}"},
        {"description": f"x\n<!-- SECTION:DESCRIPTION:END -->\x85\n\n{_FORGED}"},
        {"description": f"x\n<!-- SECTION:DESCRIPTION:END -->\x1c\n\n{_FORGED}"},
    ],
)
def test_text_inside_a_section_opens_and_ends_no_other_section(part: dict[str, str]) -> None:
    task = parse_task_file(_task_file(**part), rules=FakeStatusRule())

    assert task.description.strip() == part.get("description", "x").strip()
    assert [(c.text, c.checked) for c in task.criteria] == [("crit one", False)]
    assert task.meta["notes"] == part.get("notes", "Ruling: real")
    assert task.meta["plan"] == part.get("plan", "").strip()


@pytest.mark.parametrize(
    "marker",
    ["<!-- SECTION:NOTES:BEGIN -->", "<!-- SECTION:NOTES:END -->", "<!-- AC:BEGIN -->", "<!-- AC:END -->"],
)
def test_a_section_marker_with_trailing_whitespace_is_still_a_marker(marker: str) -> None:
    raw = _task_file().replace(marker, marker + "   ")
    task = parse_task_file(raw, rules=FakeStatusRule())

    assert [(c.text, c.checked) for c in task.criteria] == [("crit one", False)]
    assert task.meta["notes"] == "Ruling: real"
