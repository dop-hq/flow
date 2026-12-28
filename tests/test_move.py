"""`dop move` lifts the path rule for one waiting unit."""

import json
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.moves import MoveUsedEvent, UnitMovedEvent, append_move, moved_tasks, read_moves
from dopflow.protocols import Task
from dopflow.rules import BuiltinRules, start_order


def _t(tid: str, status: str = "ready", deps: list[str] | None = None, paths: list[str] | None = None) -> Task:
    return Task(id=tid, title=tid, status=status, dependencies=deps or [], paths=paths or [])  # type: ignore[arg-type]


def _files(tmp_path: Path, tasks: list[dict[str, object]], concurrency: int = 2) -> tuple[Path, Path]:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "scheduler": {"concurrency": concurrency},
                "modules": {"gate": {"type": "exec", "cmd": "true"}},
                "flows": {"build": [{"use": "gate"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": tasks}), encoding="utf-8")
    return wf, tasks_file


def _invoke(*args: str) -> Any:
    return CliRunner().invoke(app, list(args), env={"COLUMNS": "200"})


BOARD: list[dict[str, object]] = [
    {"id": "T-1", "title": "a", "status": "in_progress", "paths": ["src/pkg", "docs/a.md"]},
    {"id": "T-2", "title": "b", "status": "ready", "paths": ["src/pkg/mod.py", "docs/b.md"]},
    {"id": "T-3", "title": "c", "status": "in_progress", "paths": ["docs/*.md"]},
]


# ------------------------------------------------------------------ start rule (AC #1)


def test_a_moved_task_starts_beside_overlapping_running_tasks() -> None:
    running = [_t("T-1", "in_progress", paths=["src/a.py"])]
    task = _t("T-2", paths=["src/a.py"])
    board = [*running, task]
    started, waiting = start_order([task], board, running, BuiltinRules(), lanes=2, taken=1)
    assert started == [] and waiting[0][1].startswith("path src/a.py overlaps")
    started, waiting = start_order([task], board, running, BuiltinRules(), lanes=2, taken=1, moved={"T-2"})
    assert started == [task] and waiting == []


def test_a_moved_task_still_waits_for_its_dependencies() -> None:
    running = [_t("T-1", "in_progress", paths=["src/a.py"])]
    task = _t("T-2", deps=["T-1"], paths=["src/a.py"])
    started, waiting = start_order([task], [*running, task], running, BuiltinRules(), lanes=2, taken=1, moved={"T-2"})
    assert started == []
    assert waiting == [(task, "dependency T-1 is in_progress, not done")]


def test_a_moved_task_takes_the_next_free_lane_first() -> None:
    running = [_t("T-1", "in_progress", paths=["src/a.py"])]
    other = _t("T-2", paths=["src/b.py"])
    task = _t("T-3", paths=["src/a.py"])
    started, waiting = start_order([other, task], [*running, other, task], running, BuiltinRules(), lanes=2, taken=1, moved={"T-3"})
    assert started == [task]
    assert waiting == [(other, "every lane is taken (2 of 2)")]


def test_a_move_holds_until_it_is_used(tmp_path: Path) -> None:
    append_move(tmp_path, UnitMovedEvent(task_id="T-2"))
    assert moved_tasks(tmp_path) == {"T-2"}
    append_move(tmp_path, MoveUsedEvent(task_id="T-2"))
    assert moved_tasks(tmp_path) == set()


def test_a_move_holds_only_while_the_board_shows_the_status_it_was_moved_in(tmp_path: Path) -> None:
    append_move(tmp_path, UnitMovedEvent(task_id="T-2", status="ready"))
    assert moved_tasks(tmp_path, [_t("T-2", "ready")]) == {"T-2"}
    assert moved_tasks(tmp_path, [_t("T-2", "done")]) == set()
    assert moved_tasks(tmp_path, [_t("T-2", "in_progress")]) == set()
    assert moved_tasks(tmp_path, []) == set()


# ------------------------------------------------------------------ dop move (AC #2)


def test_dry_run_names_the_running_units_and_paths_it_would_overlap_and_records_nothing(tmp_path: Path) -> None:
    wf, tasks_file = _files(tmp_path, BOARD)
    runs = tmp_path / "runs"
    res = _invoke("move", "T-2", "--dry-run", "--workflow", str(wf), "--tasks", str(tasks_file), "--runs-dir", str(runs))
    assert res.exit_code == 0, res.output
    assert "T-1: src/pkg/mod.py overlaps src/pkg" in res.output
    assert "T-3: docs/b.md overlaps docs/*.md" in res.output
    assert "docs/a.md" not in res.output
    assert "dry run: nothing recorded" in res.output
    assert read_moves(runs) == []


def test_move_journals_the_move_with_its_overlaps_and_plan_starts_the_unit(tmp_path: Path) -> None:
    wf, tasks_file = _files(tmp_path, BOARD, concurrency=3)
    runs = tmp_path / "runs"
    plan = ["plan", str(wf), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(runs)]
    assert "T-2: path src/pkg/mod.py overlaps src/pkg of in-progress task T-1" in _invoke(*plan).output

    res = _invoke("move", "T-2", "--workflow", str(wf), "--tasks", str(tasks_file), "--runs-dir", str(runs))
    assert res.exit_code == 0, res.output
    assert "moved T-2" in res.output
    lines = [json.loads(ln) for ln in (runs / "moves.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["event"] == "unit_moved" and lines[0]["task_id"] == "T-2" and lines[0]["ts"]
    assert lines[0]["overlaps"] == [
        {"task_id": "T-1", "path": "src/pkg/mod.py", "theirs": "src/pkg"},
        {"task_id": "T-3", "path": "docs/b.md", "theirs": "docs/*.md"},
    ]
    assert "Planned task: T-2" in _invoke(*plan).output


def test_move_names_dependencies_the_unit_still_waits_for(tmp_path: Path) -> None:
    board = [*BOARD, {"id": "T-4", "title": "d", "status": "ready", "dependencies": ["T-1"], "paths": ["src/pkg"]}]
    wf, tasks_file = _files(tmp_path, board)
    res = _invoke("move", "T-4", "--dry-run", "--workflow", str(wf), "--tasks", str(tasks_file), "--runs-dir", str(tmp_path / "r"))
    assert res.exit_code == 0, res.output
    assert "it still waits: dependency T-1 is in_progress, not done" in res.output


def test_move_refuses_a_task_the_intake_skips_or_one_that_runs(tmp_path: Path) -> None:
    board = [*BOARD, {"id": "T-5", "title": "e", "status": "done"}]
    wf, tasks_file = _files(tmp_path, board)
    runs = tmp_path / "runs"
    for tid in ("T-5", "T-1", "T-404"):
        res = _invoke("move", tid, "--workflow", str(wf), "--tasks", str(tasks_file), "--runs-dir", str(runs))
        assert res.exit_code == 1, (tid, res.output)
        assert "move failed" in res.output
    assert read_moves(runs) == []
