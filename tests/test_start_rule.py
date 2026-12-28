import logging
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.protocols import Task
from dopflow.rules import BuiltinRules, paths_overlap, start_order
from dopflow.schema import load_workflow
from dopflow.testing import FakeTaskProvider


def _t(tid: str, status: str = "ready", deps: list[str] | None = None, paths: list[str] | None = None) -> Task:
    return Task(id=tid, title=tid, status=status, dependencies=deps or [], paths=paths or [])  # type: ignore[arg-type]


# ------------------------------------------------------------------ dependencies (AC #1)


def test_a_task_starts_once_every_dependency_is_done() -> None:
    task = _t("C", deps=["A", "B"])
    board = [_t("A", "done"), _t("B", "done"), task]
    assert BuiltinRules().start(task, board, []) is None


def test_a_task_waits_for_a_dependency_not_done_and_names_it() -> None:
    task = _t("C", deps=["A", "B"])
    board = [_t("A", "done"), _t("B", "in_review"), task]
    assert BuiltinRules().start(task, board, []) == "dependency B is in_review, not done"


class _LookupProvider(FakeTaskProvider):
    """FakeTaskProvider whose `get_task` also resolves extra (e.g. archived) tasks absent from `list_tasks`."""

    def __init__(self, active: list[Task], extra: list[Task] | None = None) -> None:
        super().__init__(active)
        self._extra = {t.id: t for t in (extra or [])}

    def get_task(self, task_id: str) -> Task:
        try:
            return super().get_task(task_id)
        except KeyError:
            if task_id in self._extra:
                return self._extra[task_id]
            raise


def test_archived_done_dependency_is_met_and_logged_at_info(caplog: pytest.LogCaptureFixture) -> None:
    archived = Task(id="TASK-10", title="old", status="done", meta={"archived": True})
    task = _t("TASK-20", deps=["TASK-10"])
    provider = _LookupProvider([task], extra=[archived])
    with caplog.at_level(logging.INFO, logger="dopflow.rules"):
        assert BuiltinRules().start(task, [task], [], provider=provider) is None
    assert any(
        r.levelno == logging.INFO and "TASK-10" in r.message and "archived" in r.message for r in caplog.records
    )


def test_archived_non_done_dependency_blocks_as_usual() -> None:
    archived = Task(id="TASK-10", title="old", status="in_review", meta={"archived": True})
    task = _t("TASK-20", deps=["TASK-10"])
    provider = _LookupProvider([task], extra=[archived])
    assert BuiltinRules().start(task, [task], [], provider=provider) == "dependency TASK-10 is in_review, not done"


@pytest.mark.parametrize("with_provider", [True, False])
def test_a_dependency_that_is_not_found_holds_the_task(with_provider: bool) -> None:
    task = _t("C", deps=["TASK-404"])
    provider = _LookupProvider([task]) if with_provider else None
    assert BuiltinRules().start(task, [task], [], provider=provider) == "dependency TASK-404 not found on the board"


def test_a_dependency_the_board_cannot_read_holds_the_task() -> None:
    class _Unreadable(FakeTaskProvider):
        def get_task(self, task_id: str) -> Task:
            raise RuntimeError("disk on fire")

    task = _t("C", deps=["TASK-1"])
    reason = BuiltinRules().start(task, [task], [], provider=_Unreadable([task]))
    assert reason == "dependency TASK-1 cannot be read: disk on fire"


def test_start_order_passes_provider_for_absent_dependencies() -> None:
    archived_done = Task(id="A-DONE", title="a", status="done", meta={"archived": True})
    archived_open = Task(id="A-OPEN", title="b", status="todo", meta={"archived": True})
    t1 = _t("T-1", deps=["A-DONE"])
    t2 = _t("T-2", deps=["A-OPEN"])
    board = [t1, t2]
    provider = _LookupProvider(board, extra=[archived_done, archived_open])
    started, waiting = start_order(board, board, [], BuiltinRules(), lanes=2, provider=provider)
    assert [t.id for t in started] == ["T-1"]
    assert [(t.id, reason) for t, reason in waiting] == [("T-2", "dependency A-OPEN is todo, not done")]


def test_start_order_fills_the_lanes_past_a_task_whose_dependency_is_not_found() -> None:
    board = [_t("T-1"), _t("T-2", deps=["TASK-404"]), _t("T-3")]
    started, waiting = start_order(board, board, [], BuiltinRules(), lanes=2, provider=_LookupProvider(board))
    assert [t.id for t in started] == ["T-1", "T-3"]
    assert [(t.id, reason) for t, reason in waiting] == [("T-2", "dependency TASK-404 not found on the board")]


def test_dependencies_apply_with_conflict_rule_none() -> None:
    task = _t("C", deps=["A"])
    assert BuiltinRules(conflict_rule="none").start(task, [_t("A", "todo"), task], []) is not None


# ------------------------------------------------------------------ hard-paths (AC #2)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("src/x.py", "src/x.py"),
        ("./src/x.py", "src/x.py"),
        ("src", "src/x.py"),
        ("src/", "src/pkg/x.py"),
        ("src/*.py", "src/x.py"),
        ("src/**", "src/pkg/x.py"),
        ("src", "src/pkg/*.py"),
        ("src/p?g", "src/pkg/x.py"),
        ("src/*.py", "src/x*.py"),
        ("src/a", "src/*/x.py"),
        ("src/a/*.py", "src/*/x.py"),
        ("src/pkg/**", "src/**/*.md"),
        ("src/**/x.py", "src/a/b/x.py"),
        ("src/*", "src/a/b.py"),
    ],
)
def test_paths_overlap(a: str, b: str) -> None:
    assert paths_overlap(a, b)
    assert paths_overlap(b, a)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("src/x.py", "src/y.py"),
        ("src/x", "src/xy.py"),
        ("src/*.py", "tests/x.py"),
        ("docs/*.md", "src"),
        ("src/*.py", "src/*.md"),
        ("src/a/*.py", "src/b/*.py"),
        ("src/*.py", "src/a/b.py"),
        ("src/**/*.py", "docs/x.py"),
    ],
)
def test_paths_do_not_overlap(a: str, b: str) -> None:
    assert not paths_overlap(a, b)
    assert not paths_overlap(b, a)


def test_a_task_waits_while_its_paths_overlap_a_running_task_and_names_both() -> None:
    task = _t("B", paths=["src/dopflow/rules.py"])
    running = [_t("X", "in_progress", paths=["docs"]), _t("A", "in_progress", paths=["src/dopflow"])]
    assert (
        BuiltinRules().start(task, [task, *running], running)
        == "path src/dopflow/rules.py overlaps src/dopflow of running task A"
    )
    globbed = [_t("A", "in_progress", paths=["src/**/*.py"])]
    assert "running task A" in (BuiltinRules().start(task, [task, *globbed], globbed) or "")


def test_a_task_without_paths_never_waits_for_paths() -> None:
    task = _t("B")
    running = [_t("A", "in_progress", paths=["src"])]
    assert BuiltinRules().start(task, [task, *running], running) is None
    # nor does a running task without paths block one with paths
    task2 = _t("C", paths=["src"])
    assert BuiltinRules().start(task2, [task2, _t("A")], [_t("A", "in_progress")]) is None


def test_conflict_rule_none_ignores_paths() -> None:
    task = _t("B", paths=["src"])
    running = [_t("A", "in_progress", paths=["src"])]
    assert BuiltinRules(conflict_rule="none").start(task, [task, *running], running) is None


# ------------------------------------------------------------------ config (AC #3)


def _workflow(tmp_path: Path, tasks: dict[str, object], steps: list[dict[str, object]] | None = None) -> Path:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "tasks": tasks,
                "modules": {"gate": {"type": "exec", "cmd": "true"}},
                "flows": {"build": steps or [{"use": "gate"}]},
            }
        ),
        encoding="utf-8",
    )
    return wf


def test_workflow_wires_conflict_rule_into_the_rules(tmp_path: Path) -> None:
    assert load_workflow(_workflow(tmp_path, {})).rules().conflict_rule == "hard-paths"
    assert load_workflow(_workflow(tmp_path, {"conflict_rule": "none"})).rules().conflict_rule == "none"


def test_validate_fails_on_an_unknown_conflict_rule(tmp_path: Path) -> None:
    res = CliRunner().invoke(app, ["validate", str(_workflow(tmp_path, {"conflict_rule": "soft-paths"}))])
    assert res.exit_code == 1
    assert "conflict_rule" in res.output


def test_validate_fails_on_a_step_level_conflict_rule(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {}, [{"use": "gate", "conflict_rule": "none"}])
    res = CliRunner().invoke(app, ["validate", str(wf)], env={"COLUMNS": "200"})
    assert res.exit_code == 1
    assert "tasks.conflict_rule" in res.output


# ------------------------------------------------------------------ dop plan (AC #4)


def test_plan_lists_admitted_tasks_that_wait_and_why(tmp_path: Path) -> None:
    wf = _workflow(tmp_path, {})
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(
        yaml.safe_dump(
            {
                "tasks": [
                    {"id": "T-1", "title": "a", "status": "in_progress", "paths": ["src/pkg"]},
                    {"id": "T-2", "title": "b", "status": "ready", "dependencies": ["T-9"]},
                    {"id": "T-3", "title": "c", "status": "ready", "paths": ["src/pkg/mod.py"]},
                    {"id": "T-4", "title": "d", "status": "ready", "dependencies": ["T-1"]},
                    {"id": "T-5", "title": "e", "status": "ready", "paths": ["docs"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    res = CliRunner().invoke(
        app,
        ["plan", str(wf), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    assert "Admitted, would wait:" in res.output
    assert "T-2: dependency T-9 not found on the board" in res.output
    assert "T-3: path src/pkg/mod.py overlaps src/pkg of in-progress task T-1" in res.output
    assert "T-4: dependency T-1 is in_progress, not done" in res.output
    assert "Planned task: T-5" in res.output


def _plan_wave(tmp_path: Path, tasks: list[dict[str, object]], concurrency: int) -> str:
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
    res = CliRunner().invoke(
        app,
        ["plan", str(wf), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(tmp_path / "r")],
        env={"COLUMNS": "200"},
    )
    assert res.exit_code == 0, res.output
    return res.output


def _section(output: str, title: str) -> list[str]:
    lines = output.splitlines()
    start = lines.index(title) + 1
    end = next((i for i in range(start, len(lines)) if not lines[i].startswith("  T-")), len(lines))
    return [line.strip() for line in lines[start:end]]


def test_plan_simulates_the_start_order_of_a_wave_before_anything_runs(tmp_path: Path) -> None:
    out = _plan_wave(
        tmp_path,
        [
            {"id": "T-1", "title": "a", "status": "ready", "paths": ["dopflow.yaml"]},
            {"id": "T-2", "title": "b", "status": "ready", "paths": ["./dopflow.yaml", "src/b.py"]},
            {"id": "T-3", "title": "c", "status": "ready", "paths": ["src/c.py"]},
            {"id": "T-4", "title": "d", "status": "ready", "dependencies": ["T-3"]},
        ],
        concurrency=3,
    )
    assert _section(out, "Admitted, would start first:") == ["T-1", "T-3"]
    assert _section(out, "Admitted, would wait:") == [
        "T-2: path ./dopflow.yaml overlaps dopflow.yaml of task T-1, which would start first",
        "T-4: dependency T-3 would start first, not done",
    ]


def test_plan_starts_every_admitted_task_without_overlap_up_to_the_lane_count(tmp_path: Path) -> None:
    tasks: list[dict[str, object]] = [
        {"id": f"T-{i}", "title": str(i), "status": "ready", "paths": [f"src/m{i}.py"]} for i in range(1, 4)
    ]
    out = _plan_wave(tmp_path, tasks, concurrency=3)
    assert _section(out, "Admitted, would start first:") == ["T-1", "T-2", "T-3"]
    assert "Admitted, would wait:" not in out

    out = _plan_wave(tmp_path, tasks, concurrency=2)
    assert _section(out, "Admitted, would start first:") == ["T-1", "T-2"]
    assert _section(out, "Admitted, would wait:") == ["T-3: waits: no free slot"]


def test_plan_with_no_run_in_progress_words_a_simulated_start(tmp_path: Path) -> None:
    out = _plan_wave(
        tmp_path,
        [
            {"id": "T-1", "title": "a", "status": "ready", "paths": ["src/a.py"]},
            {"id": "T-2", "title": "b", "status": "ready", "paths": ["src/a.py"]},
            {"id": "T-3", "title": "c", "status": "ready", "paths": ["src/c.py"]},
        ],
        concurrency=1,
    )
    assert out.splitlines()[0] == "Preview: a simulated start, nothing runs from this command."
    assert _section(out, "Admitted, would wait:") == [
        "T-2: path src/a.py overlaps src/a.py of task T-1, which would start first",
        "T-3: waits: no free slot",
    ]
    assert "running task" not in out
    assert "every lane is taken" not in out
