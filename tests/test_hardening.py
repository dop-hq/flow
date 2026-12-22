import asyncio
import shlex
from pathlib import Path

import pytest

from dopflow.engine import default_exec_runner, render_template
from dopflow.schema import WorkflowSpec


def _wf(tasks: dict) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "version": 1,
            "name": "w",
            "entry": "build",
            "tasks": tasks,
            "modules": {"m": {"type": "exec", "cmd": "true"}},
            "flows": {"build": [{"use": "m"}]},
        }
    )


def test_render_template_quotes_values_but_drops_missing_ones() -> None:
    ctx = {"task": {"id": "TASK-1", "title": "x; touch pwned"}}
    out = render_template("run {{task.id}} {{task.title}} {{milestone}}", ctx, quote=shlex.quote)
    assert out == "run TASK-1 'x; touch pwned' "


def test_exec_template_values_cannot_inject_shell(tmp_path: Path) -> None:
    ctx = {"task": {"title": "$(touch pwned1); touch pwned2"}}
    cmd = render_template("echo {{task.title}}", ctx, quote=shlex.quote)
    res = asyncio.run(default_exec_runner(cmd, tmp_path, {}))
    assert res.returncode == 0
    assert res.stdout.strip() == "$(touch pwned1); touch pwned2"
    assert not (tmp_path / "pwned1").exists()
    assert not (tmp_path / "pwned2").exists()


def test_engine_resolves_relative_runs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Runners start in the lane worktree, so every path the engine hands them must be absolute.
    from dopflow.engine import StepEngine

    monkeypatch.chdir(tmp_path)
    engine = StepEngine(_wf({"provider": "yaml"}), runs_dir=Path(".dopflow/runs"))
    assert engine.runs_dir == (tmp_path / ".dopflow" / "runs").resolve()


def test_dev_tools_are_a_default_uv_group() -> None:
    """The gate runs `uv run pytest` in a fresh lane worktree. `uv run` installs default
    dependency groups but no extras; with pytest only an extra, the lane's venv lacks it
    and the command falls back to whatever pytest is on PATH (the main checkout's)."""
    import tomllib

    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    dev = " ".join(pyproject.get("dependency-groups", {}).get("dev", []))
    assert "pytest" in dev and "ruff" in dev
    assert "dev" not in pyproject["project"].get("optional-dependencies", {})


def test_run_and_runs_dir_placeholders_render_absolute_paths(tmp_path: Path) -> None:
    from dopflow.engine.context import _task_context

    run_dir = tmp_path / "runs" / "20261209T000000Z-abc12345"
    ctx = _task_context(None, fresh=True, outputs={}, run_dir=run_dir)
    out = render_template("{{run.id}}|{{run.dir}}|{{runs.dir}}", ctx)
    assert out == f"20261209T000000Z-abc12345|{run_dir.resolve()}|{run_dir.resolve().parent}"


def test_agent_prompts_name_the_runs_directory() -> None:
    for name in ("implement", "review"):
        text = (Path(__file__).parent.parent / "prompts" / f"{name}.md").read_text()
        assert "{{runs.dir}}" in text and "{{run.dir}}" in text
