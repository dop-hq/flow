"""Unit tests for `YamlTaskProvider`."""

from __future__ import annotations

import fcntl
import multiprocessing
import os
import stat
from pathlib import Path

import pytest
import yaml

from dopflow.plugin import TaskSpec
from dopflow_yaml.provider import YamlTaskProvider

HAND_KEPT = """\
version: 2
owner: Jürgen
tasks:
  - id: TASK-1
    title: Prüfung
    status: ready
    estimate: 3
    owner: Zoë
    criteria:
      - läuft
    meta:
      definition_of_done: [geprüft]
      source: Büro
  - id: TASK-2
    title: other
"""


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


def test_a_write_changes_only_its_own_fields_and_keeps_the_rest(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text(HAND_KEPT, encoding="utf-8")
    provider = YamlTaskProvider(path)
    provider.set_status("TASK-1", "in_progress", note="begonnen", owner="lane-1")
    provider.add_comment("TASK-1", "für später")
    provider.record_run("TASK-1", "20261224-0103-fec7")
    provider.edit_labels("TASK-2", ["neu"], [])

    written = path.read_text(encoding="utf-8")
    expected = yaml.safe_load(HAND_KEPT)
    first, second = expected["tasks"]
    first["status"] = "in_progress"
    first["runs"] = ["20261224-0103-fec7"]
    first["meta"] |= {"notes": ["begonnen"], "owner": "lane-1", "comments": ["für später"]}
    second["labels"] = ["neu"]
    assert yaml.safe_load(written) == expected
    for text in ("Jürgen", "Prüfung", "Zoë", "läuft", "geprüft", "Büro", "für später"):
        assert text in written
    assert [i.text for i in YamlTaskProvider(path).get_task("TASK-1").dod] == ["geprüft"]


def test_a_top_level_list_stays_a_list_and_a_string_note_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text("- {id: T-1, title: a, meta: {notes: first}, extra: 1}\n", encoding="utf-8")
    provider = YamlTaskProvider(path)
    provider.append_note("T-1", "second")
    provider.create_task(TaskSpec(title="b"))
    items = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert items[0] == {"id": "T-1", "title": "a", "meta": {"notes": ["first", "second"]}, "extra": 1}
    assert [i["id"] for i in items] == ["T-1", "TASK-1"]


def test_a_write_to_one_task_leaves_a_yaml_alias_of_its_values_alone(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text(
        "- {id: T-1, title: a, labels: &l [x], meta: &m {notes: [n]}}\n"
        "- {id: T-2, title: b, labels: *l, meta: *m}\n",
        encoding="utf-8",
    )
    provider = YamlTaskProvider(path)
    provider.edit_labels("T-1", ["y"], [])
    provider.set_status("T-1", "blocked", note="why", owner="lane-1")
    other = YamlTaskProvider(path).get_task("T-2")
    assert (other.labels, other.meta) == (["x"], {"notes": ["n"]})


def test_a_write_goes_through_a_symlink_and_keeps_the_file_mode(tmp_path: Path) -> None:
    target = tmp_path / "shared" / "board.yaml"
    target.parent.mkdir()
    target.write_text("tasks:\n- {id: T-1, title: a}\n", encoding="utf-8")
    target.chmod(0o640)
    link = tmp_path / "tasks.yaml"
    link.symlink_to(target)
    YamlTaskProvider(link).set_status("T-1", "done")
    assert link.is_symlink()
    assert YamlTaskProvider(target).get_task("T-1").status == "done"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert [p.name for p in target.parent.iterdir()] == ["board.yaml"]


def test_a_new_file_has_the_mode_the_umask_gives(tmp_path: Path) -> None:
    old = os.umask(0o027)
    try:
        YamlTaskProvider(tmp_path / "tasks.yaml").create_task(TaskSpec(title="a"))
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "tasks.yaml").stat().st_mode) == 0o640


def test_a_failed_write_leaves_the_file_and_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.yaml"
    before = "tasks:\n- {id: T-1, title: a}\n"
    path.write_text(before, encoding="utf-8")
    provider = YamlTaskProvider(path)

    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        provider.set_status("T-1", "done")
    assert path.read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == ["tasks.yaml"]


def _append_notes(path: Path, writer: str, count: int) -> None:
    provider = YamlTaskProvider(path)
    for i in range(count):
        provider.append_note("T-1", f"{writer}-{i}")


def test_processes_writing_at_once_lose_no_update(tmp_path: Path) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text("tasks:\n- {id: T-1, title: a}\n", encoding="utf-8")
    context = multiprocessing.get_context("fork")
    writers = [context.Process(target=_append_notes, args=(path, w, 40)) for w in "abcd"]
    for p in writers:
        p.start()
    for p in writers:
        p.join(60)
    assert [p.exitcode for p in writers] == [0, 0, 0, 0]
    notes = YamlTaskProvider(path).get_task("T-1").meta["notes"]
    assert sorted(notes) == sorted(f"{w}-{i}" for w in "abcd" for i in range(40))


def test_a_write_holds_the_lock_from_reading_to_replacing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "tasks.yaml"
    path.write_text("tasks:\n- {id: T-1, title: a}\n", encoding="utf-8")
    provider = YamlTaskProvider(path)
    locked: list[bool] = []

    def probe() -> None:
        fd = os.open(tmp_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked.append(False)
        except BlockingIOError:
            locked.append(True)
        finally:
            os.close(fd)

    read, replace = Path.read_text, os.replace
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (probe(), read(self, *a, **k))[1])
    monkeypatch.setattr(os, "replace", lambda *a: (probe(), replace(*a))[1])
    provider.set_status("T-1", "done")
    assert locked == [True, True]


def test_a_write_keeps_every_character_of_a_text(tmp_path: Path) -> None:
    provider = YamlTaskProvider(tmp_path / "tasks.yaml")
    breaks = ["\x85", "\u2028", "\u2029", "\r", "\r\n", "\n", "\t", "\ufeff", "\x00", "\x7f", "\U0001f600"]
    texts = [t for c in breaks for t in (c, f"a{c}b", f"a {c}", f"{c} b", f"a{c}{c}b", f"ü: {c}#'\"")]
    provider.create_task(TaskSpec(title="t", criteria=texts))
    for text in texts:
        provider.append_note("TASK-1", text)
    task = YamlTaskProvider(tmp_path / "tasks.yaml").get_task("TASK-1")
    assert task.meta["notes"] == texts
    assert [c.text for c in task.criteria] == texts
