"""Unit tests for `YamlTaskProvider`."""

from __future__ import annotations

from pathlib import Path

import yaml

from dopflow.plugin import TaskSpec
from dopflow_yaml.provider import YamlTaskProvider


def test_yaml_task_provider_claim_status_comment_and_create(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.yaml"
    provider = YamlTaskProvider(tasks_file)
    created = provider.create_task(TaskSpec(title="First task", tier="standard", status="ready")).task
    assert created.id == "TASK-1"
    assert created.status == "ready"
    assert provider.claim("TASK-1", "lane-a") is True
    assert provider.claim("TASK-1", "lane-b") is False

    provider.add_comment("TASK-1", "Ask: confirm edge case")
    provider.set_status("TASK-1", "in_review", note="pushed abc123")

    reloaded = YamlTaskProvider(tasks_file)
    t = reloaded.get_task("TASK-1")
    assert t.status == "in_review"
    assert t.meta["owner"] == "lane-a"
    assert t.meta["comments"] == ["Ask: confirm edge case"]
    assert t.meta["notes"] == ["pushed abc123"]


def test_yaml_set_status_owner_and_labels(tmp_path: Path) -> None:
    f = tmp_path / "tasks.yaml"
    f.write_text("tasks:\n  - id: TASK-1\n    title: t\n    labels: [old]\n", encoding="utf-8")
    YamlTaskProvider(f).set_status("TASK-1", "in_progress", owner="lane-TASK-1")
    YamlTaskProvider(f).edit_labels("TASK-1", ["new"], ["old"])
    t = YamlTaskProvider(f).get_task("TASK-1")
    assert (t.status, t.meta["owner"], t.labels) == ("in_progress", "lane-TASK-1", ["new"])


def test_yaml_tasks_read_meta_definition_of_done_as_dod(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    item = {"id": "T", "title": "t", "meta": {"definition_of_done": ["(human) d"], "notes": "n"}}
    path.write_text(yaml.safe_dump({"tasks": [item]}), encoding="utf-8")
    task = YamlTaskProvider(path).get_task("T")
    assert [(i.text, i.verifier) for i in task.dod] == [("(human) d", "human")]
    assert task.meta == {"notes": "n"}


def test_the_yaml_provider_creates_a_task_from_a_spec(tmp_path: Path) -> None:
    provider = YamlTaskProvider(tmp_path / "tasks.yaml")
    provider.create_task(TaskSpec(title="first"))
    made = provider.create_task(
        TaskSpec(title="Fix", status="ready", labels=["fix"], criteria=["works"], dependencies=["TASK-1"], tier="small")
    )
    assert made.labels_dropped == []
    assert made.task.id == "TASK-2" and made.task.status == "ready" and made.task.labels == ["fix"]
    reread = YamlTaskProvider(tmp_path / "tasks.yaml").get_task("TASK-2")
    assert [c.text for c in reread.criteria] == ["works"] and reread.dependencies == ["TASK-1"]
    assert reread.tier == "small"


def test_yaml_provider_records_runs_in_order_and_reloads(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    provider = YamlTaskProvider(path)
    provider.create_task(TaskSpec(title="Tracked", status="ready"))
    assert provider.get_task("TASK-1").runs == []

    provider.record_run("TASK-1", "20261215-1000-aaaa")
    provider.record_run("TASK-1", "20261215-1000-aaaa")  # deduplicated
    provider.record_run("TASK-1", "20261215-1005-bbbb")

    reloaded = YamlTaskProvider(path).get_task("TASK-1")
    assert reloaded.runs == ["20261215-1000-aaaa", "20261215-1005-bbbb"]


def test_sync_reads_outside_changes_and_a_write_keeps_them(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text("tasks:\n- {id: T-1, title: a, status: todo}\n- {id: T-2, title: b, status: ready}\n", encoding="utf-8")
    ours, theirs = YamlTaskProvider(path), YamlTaskProvider(path)
    theirs.set_status("T-1", "ready")
    assert ours.get_task("T-1").status == "todo"
    ours.sync()
    assert ours.get_task("T-1").status == "ready"
    theirs.set_status("T-1", "blocked")
    ours.set_status("T-2", "in_progress")
    assert [t.status for t in YamlTaskProvider(path).list_tasks()] == ["blocked", "in_progress"]
