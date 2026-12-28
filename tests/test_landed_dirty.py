"""A lane that lands with uncommitted changes warns in `dop run`, `dop status` and `dop report`."""

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.schema import WorkflowSpec
from dopflow.validation import validate_workflow


def _workflow(tmp_path: Path, *, leave_new_file: bool, pool: bool = False) -> Path:
    impl = "echo a > kept.txt && git add kept.txt && git commit -qm kept"
    if leave_new_file:
        impl += " && echo b > left.txt"
    flows: dict[str, object] = {"build": [{"use": "impl"}], "land": [{"use": "merge"}]}
    if pool:
        flows["unit"] = flows["build"]
        flows["build"] = [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}]
    data = {
        "name": "demo",
        "entry": "build",
        "scheduler": {"land": "land"},
        "tasks": {"provider": "yaml"},
        "modules": {
            "impl": {"type": "exec", "cmd": impl},
            "merge": {
                "type": "exec",
                "access": "base-write",
                "lock": "base",
                "cmd": "git -C {{base.dir}} merge -q --ff-only {{lane.branch}}",
            },
        },
        "flows": flows,
    }
    path = tmp_path / "workflow.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _project(tmp_path: Path) -> tuple[list[str], Path]:
    from test_wave import _repo

    repo = _repo(tmp_path)
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "t", "status": "ready"}]}), encoding="utf-8")
    policy = tmp_path / "policy.yaml"
    policy.write_text("version: 1\n", encoding="utf-8")
    runs = tmp_path / "runs"
    args = ["--tasks", str(tasks), "--policy", str(policy), "--repo", str(repo), "--runs-dir", str(runs)]
    return args, runs


def _dirty_lines(output: str) -> list[str]:
    return [ln for ln in " ".join(output.split()).split("warning: ") if "uncommitted changes" in ln.lower()]


def _check(tmp_path: Path, *, pool: bool) -> None:
    args, runs = _project(tmp_path)
    workflow = _workflow(tmp_path, leave_new_file=True, pool=pool)
    cli = CliRunner()
    env = {"COLUMNS": "400"}

    run = cli.invoke(app, ["run", str(workflow), *args], env=env)
    assert run.exit_code == 0, run.output
    assert "lane-T-1" in run.output and "uncommitted changes" in run.output

    status = cli.invoke(app, ["status", "--runs-dir", str(runs)], env=env)
    assert status.exit_code == 0, status.output
    assert "uncommitted changes" in status.output and "lane-T-1" in status.output

    report = cli.invoke(app, ["report", "--runs-dir", str(runs)], env=env)
    assert report.exit_code == 0, report.output
    assert _dirty_lines(report.output.replace("Warning:", "warning:")), report.output


def test_a_landed_lane_with_uncommitted_changes_warns(tmp_path: Path) -> None:
    _check(tmp_path, pool=False)


@pytest.mark.usefixtures("pool_order")
@pytest.mark.order_free
def test_a_landed_unit_lane_of_a_wave_with_uncommitted_changes_warns(tmp_path: Path) -> None:
    _check(tmp_path, pool=True)


def test_a_clean_landed_lane_warns_about_nothing(tmp_path: Path) -> None:
    args, _ = _project(tmp_path)
    run = CliRunner().invoke(app, ["run", str(_workflow(tmp_path, leave_new_file=False)), *args])
    assert run.exit_code == 0, run.output
    assert "uncommitted changes" not in run.output


def _flows(**flows: object) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {"name": "w", "entry": "build", "modules": {"a": {"type": "exec", "cmd": "true"}}, "flows": flows}
    )


def test_validate_warns_about_a_flow_no_entry_reaches(tmp_path: Path) -> None:
    wf = _flows(build=[{"use": "a"}], orphan=[{"use": "a"}])
    report = validate_workflow(wf, tmp_path)
    assert report.errors == []
    assert [w for w in report.warnings if "'orphan'" in w]
    assert not [w for w in report.warnings if "'build'" in w]


def test_validate_counts_the_flow_an_experiment_arm_runs_as_reached(tmp_path: Path) -> None:
    wf = _flows(build=[{"use": "a"}], arm=[{"use": "a"}])
    assert validate_workflow(wf, tmp_path, arm_flows=["arm"]).warnings == []
