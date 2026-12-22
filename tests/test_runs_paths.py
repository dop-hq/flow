"""Every command takes the runs and worktrees directories from `paths` in the policy."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from dopflow import cli
from dopflow.cli import app


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "--allow-empty", "-m", "init")
    return path.resolve()


def _workflow(tmp_path: Path) -> tuple[Path, Path]:
    wf = tmp_path / "workflow.yaml"
    wf.write_text(
        yaml.safe_dump(
            {
                "name": "paths-demo",
                "entry": "build",
                "tasks": {"provider": "yaml"},
                "modules": {"work": {"type": "exec", "cmd": "pwd"}},
                "flows": {"build": [{"use": "work"}]},
            }
        ),
        encoding="utf-8",
    )
    tasks = tmp_path / "tasks.yaml"
    tasks.write_text(yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8")
    return wf, tasks


def _run(wf: Path, tasks: Path, repo: Path, *extra: str) -> str:
    args = ["run", str(wf), "--tasks", str(tasks), "--repo", str(repo), "--no-land", "--harness", "claude", *extra]
    res = CliRunner().invoke(app, args)
    assert res.exit_code == 0, res.output
    return res.output


def _run_ids(runs: Path) -> list[str]:
    return sorted(p.name for p in runs.iterdir() if (p / "events.jsonl").is_file()) if runs.is_dir() else []


def test_a_run_in_a_linked_worktree_journals_under_the_main_checkout(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-q", "-b", "side", str(linked))
    wf, tasks = _workflow(tmp_path)

    _run(wf, tasks, linked)

    ids = _run_ids(main / ".dopflow" / "runs")
    assert len(ids) == 1
    assert not (linked / ".dopflow" / "runs").exists()
    assert (main / ".dopflow" / "worktrees").is_dir()
    assert not (linked / ".dopflow" / "worktrees").exists()

    # the audit line a board comment ends with still answers once the linked worktree is gone
    _git(main, "worktree", "remove", "--force", str(linked))
    assert not linked.exists()
    ref = f"{ids[0]}/T-1/work#1"
    res = CliRunner().invoke(app, ["audit", ref, "--repo", str(main)])
    assert res.exit_code == 0, res.output
    assert ids[0] in res.output


def test_paths_in_the_policy_set_both_directories(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "paths:\n  runs: '{repo}/.state/journals'\n  worktrees: " + json.dumps(str(tmp_path / "lanes")) + "\n",
        encoding="utf-8",
    )
    wf, tasks = _workflow(tmp_path)

    _run(wf, tasks, main, "--policy", str(policy))

    assert len(_run_ids(main / ".state" / "journals")) == 1
    assert not (main / ".dopflow" / "runs").exists()
    assert any((tmp_path / "lanes").iterdir())


def test_runs_dir_on_a_command_wins_over_the_setting(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  runs: '{repo}/.state/journals'\n", encoding="utf-8")
    wf, tasks = _workflow(tmp_path)

    _run(wf, tasks, main, "--policy", str(policy), "--runs-dir", str(tmp_path / "explicit"))

    assert len(_run_ids(tmp_path / "explicit")) == 1
    assert not (main / ".state").exists()


def test_journals_under_an_earlier_runs_directory_still_read_with_runs_dir(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    wf, tasks = _workflow(tmp_path)
    old = tmp_path / "old-runs"
    _run(wf, tasks, main, "--runs-dir", str(old))
    run_id = _run_ids(old)[0]

    res = CliRunner().invoke(app, ["audit", f"{run_id}/T-1/work#1", "--repo", str(main)])
    assert res.exit_code == 1  # the default directory holds no such run
    res = CliRunner().invoke(app, ["audit", f"{run_id}/T-1/work#1", "--repo", str(main), "--runs-dir", str(old)])
    assert res.exit_code == 0, res.output


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--json"],
        ["report", "--json"],
    ],
)
def test_commands_without_policy_option_read_the_setting_in_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    main = _repo(tmp_path / "main")
    wf, tasks = _workflow(tmp_path)
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  runs: '{repo}/.state/journals'\n", encoding="utf-8")
    _run(wf, tasks, main, "--policy", str(policy))
    monkeypatch.chdir(main)
    monkeypatch.setenv("DOP_POLICY", str(policy))

    res = CliRunner().invoke(app, argv)
    assert res.exit_code == 0, res.output
    with_setting = res.output

    monkeypatch.delenv("DOP_POLICY")
    res = CliRunner().invoke(app, argv)
    assert res.output != with_setting
    assert "T-1" in with_setting and "T-1" not in res.output


def test_a_policy_that_cannot_be_read_stops_a_default_runs_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  runs: '{branch}/x'\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(app, ["status", "--json"], env={"DOP_POLICY": str(policy)})
    assert res.exit_code == 1
    assert re.search(r"policy invalid.*\{branch\}", res.output.replace("\n", " "))


def test_a_policy_that_sets_only_paths_routes_as_no_policy_does(tmp_path: Path) -> None:
    main = _repo(tmp_path / "main")
    policy = tmp_path / "policy.yaml"
    policy.write_text("paths:\n  runs: '{repo}/.state/runs'\n", encoding="utf-8")
    wf, tasks = _workflow(tmp_path)
    out = _run(wf, tasks, main, "--policy", str(policy))
    assert "T-1" in out
    assert cli._policy_router(cli._load_optional_policy(policy), None) is None
