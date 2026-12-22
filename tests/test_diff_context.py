"""The engine puts the lane's diff against its base into every node's context."""

from __future__ import annotations

import asyncio
from pathlib import Path

from dopflow.engine import StepEngine, path_matches
from dopflow.schema import WorkflowSpec
from dopflow.testing import FakeWorkspaceProvider


def _run(tmp_path: Path, stats: list[tuple[str, int, int]], extra: dict | None = None) -> str:
    out = tmp_path / "out.txt"
    wf = WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "t",
            "entry": "build",
            **(extra or {}),
            "modules": {
                "show": {
                    "type": "exec",
                    "cmd": f"echo '{{{{diff.files}}}} {{{{diff.lines}}}} {{{{diff.touches_tests}}}}' > {out}",
                },
            },
            "flows": {"build": [{"use": "show"}]},
        }
    )
    engine = StepEngine(
        wf,
        runs_dir=tmp_path / "runs",
        workspace=FakeWorkspaceProvider(tmp_path / "ws", diff=lambda _ws: list(stats)),
        tasks=None,
    )
    asyncio.run(engine.run(only_task="TASK-1"))
    return out.read_text(encoding="utf-8").strip()


BASE_STATS = [("base.txt", 2, 1), ("src/new.py", 2, 0)]


def test_the_context_holds_files_and_lines_against_the_base(tmp_path: Path) -> None:
    assert _run(tmp_path, BASE_STATS) == "2 5 False"


def test_a_touched_test_path_sets_touches_tests(tmp_path: Path) -> None:
    assert _run(tmp_path, [*BASE_STATS, ("tests/test_a.py", 1, 0)]).endswith("True")


def test_the_workflow_names_which_paths_count_as_tests(tmp_path: Path) -> None:
    stats = [*BASE_STATS, ("spec/a.rb", 1, 0)]
    assert _run(tmp_path, stats).endswith("False")
    got = _run(tmp_path / "with_cfg", stats, {"diff": {"test_paths": ["spec/**"]}})
    assert got == "3 6 True"


def test_path_patterns() -> None:
    assert path_matches("tests/a/test_x.py", ["tests/**"])
    assert path_matches("pkg/x_test.go", ["**/*_test.go"])
    assert not path_matches("src/tests_data.py", ["tests/**"])
    assert not path_matches("a/b.py", [])


def test_diff_stats_runs_only_when_the_context_reads_diff() -> None:
    from dopflow.engine.context import _LazyDiff

    calls: list[int] = []
    diff = _LazyDiff({"touches_tests": False}, lambda: calls.append(1) or {"files": 3})
    assert calls == []
    assert diff["files"] == 3 and diff["touches_tests"] is False
    assert "lines" not in diff and calls == [1]
