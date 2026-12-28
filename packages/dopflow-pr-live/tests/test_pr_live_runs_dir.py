"""The pull request names the runs folder `dop` writes the journals to, however that folder is set."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

import dopflow.cli
from dopflow.cli import app


def _workflow() -> dict:
    return {
        "name": "wave-demo",
        "entry": "build",
        "scheduler": {"land": "land"},
        "tasks": {"provider": "yaml", "transitions": {"landed": {"to": "done"}}},
        "modules": {
            "work": {"type": "exec", "cmd": "echo work > {{task.id}}.txt && git add -A && git commit -qm work"},
            "merge": {"type": "exec", "access": "base-write", "lock": "base", "cmd": "true"},
        },
        "flows": {
            "build": [{"id": "lanes", "type": "pool", "items": "wave.units", "run": "unit"}],
            "unit": [{"use": "work"}],
            "land": [{"use": "merge"}],
        },
    }


@pytest.mark.parametrize("way", ["default-policy", "policy-flag", "runs-dir-flag"])
def test_the_pull_request_names_the_folder_that_holds_the_journal(
    way: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "workflow.yaml").write_text(yaml.safe_dump(_workflow(), sort_keys=False), encoding="utf-8")
    (repo / "tasks.yaml").write_text(
        yaml.safe_dump({"tasks": [{"id": "T-1", "title": "T-1", "status": "ready"}]}), encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".dopflow/\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    monkeypatch.chdir(repo)

    forge = tmp_path / "forge"
    forge.mkdir()
    (forge / "pr.json").write_text(json.dumps({"body": "", "isDraft": True, "labels": [], "comments": []}), encoding="utf-8")
    monkeypatch.setenv("FAKE_FORGE_DIR", str(forge))
    monkeypatch.setenv("DOP_FORGE_CMD", f"{sys.executable} {Path(__file__).parent / 'fake_forge.py'}")
    monkeypatch.delenv("DOP_POLICY", raising=False)

    runs = tmp_path / "elsewhere"
    policy: dict = {
        "accounts": {"acct": {"harness": "claude", "models": {"session": "opus"}}},
        "notifiers": ["pr-live"],
        "paths": {"worktrees": str(tmp_path / "lanes")},
    }
    if way != "runs-dir-flag":
        policy["paths"]["runs"] = str(runs)
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(yaml.safe_dump(policy), encoding="utf-8")
    missing = tmp_path / "no-policy.yaml"
    monkeypatch.setattr(dopflow.cli, "DEFAULT_POLICY_PATH", missing if way == "policy-flag" else policy_file)
    monkeypatch.setattr(dopflow.cli, "LEGACY_POLICY_PATH", missing)
    flags = {"default-policy": [], "policy-flag": ["--policy", str(policy_file)], "runs-dir-flag": ["--runs-dir", str(runs)]}

    result = CliRunner().invoke(app, ["run", "workflow.yaml", "--tasks", "tasks.yaml", *flags[way]])

    assert result.exit_code == 0, result.output
    body = json.loads((forge / "pr.json").read_text(encoding="utf-8"))["body"]
    [wave] = [p.parent for p in runs.glob("*/pr-live.json")]
    assert (wave / "events.jsonl").is_file()
    assert f"`{wave}`" in body
    assert not (repo / ".dopflow" / "runs").exists()
    assert "DOP_RUNS_DIR" not in os.environ
