"""A harness that is not installed: a start with --harness refuses it, dop validate warns about accounts."""

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app


def _setup(tmp_path: Path, *, wave: bool = False) -> tuple[Path, Path, Path]:
    flows: dict[str, list[dict[str, str]]] = {"build": [{"use": "work"}]}
    spec: dict[str, object] = {"name": "harness-demo", "entry": "build", "tasks": {"provider": "yaml"}}
    modules = {"work": {"type": "agent", "prompt": "Do the work."}}
    if wave:
        flows = {
            "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "work"}],
            "land": [{"use": "work"}],
        }
        spec["scheduler"] = {"land": "land"}
    wf_file = tmp_path / "workflow.yaml"
    wf_file.write_text(yaml.safe_dump({**spec, "modules": modules, "flows": flows}), encoding="utf-8")
    tasks_file = tmp_path / "tasks.yaml"
    tasks_file.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    return wf_file, tasks_file, tmp_path / "runs"


@pytest.mark.parametrize(
    ("command", "extra", "wave"),
    [
        ("run", [], False),
        ("run", ["--only", "T-1"], False),
        ("run", ["--detach"], False),
        ("resume", [], False),
        ("run", [], True),
    ],
    ids=["scheduler", "only", "detach", "resume", "wave"],
)
def test_a_start_with_an_uninstalled_harness_leaves_the_board_alone(
    tmp_path: Path, command: str, extra: list[str], wave: bool
) -> None:
    wf_file, tasks_file, runs_dir = _setup(tmp_path, wave=wave)
    board = tasks_file.read_text(encoding="utf-8")
    args = [command, str(wf_file), "--tasks", str(tasks_file), "--repo", str(tmp_path), "--runs-dir", str(runs_dir)]

    res = CliRunner().invoke(app, [*args, "--harness", "cluade", *extra])

    assert res.exit_code == 1, res.output
    assert "run setup failed" in res.output and "unknown harness 'cluade'" in res.output
    assert tasks_file.read_text(encoding="utf-8") == board
    assert not list(runs_dir.glob("*/events.jsonl"))


def test_validate_warns_about_accounts_whose_harness_is_not_installed(tmp_path: Path) -> None:
    wf_file, _, _ = _setup(tmp_path)
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        yaml.safe_dump({"accounts": {"here": {"harness": "claude"}, "gone": {"harness": "cluade"}}}), encoding="utf-8"
    )

    res = CliRunner().invoke(app, ["validate", str(wf_file), "--policy", str(policy), "--repo", str(tmp_path)])

    assert res.exit_code == 0, res.output
    assert "warning: account 'gone': unknown harness 'cluade'" in res.output
    assert "account 'here'" not in res.output
