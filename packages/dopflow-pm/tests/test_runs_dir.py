"""The PM agent reads the runs directory from `paths.runs` of the policy, as `dop` does."""

from __future__ import annotations

import subprocess
from pathlib import Path

from dopflow_pm.config import PmConfig, load_pm_config


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True, capture_output=True)
    return path.resolve()


def _policy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_runs_directory_defaults_to_the_main_checkouts(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    assert PmConfig().resolved_runs_dir(repo) == repo / ".dopflow" / "runs"


def test_a_linked_worktree_reads_the_main_checkouts_runs(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    linked = tmp_path / "linked"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "s", str(linked)], cwd=repo, check=True, capture_output=True)
    assert PmConfig().resolved_runs_dir(linked) == repo / ".dopflow" / "runs"


def test_paths_runs_of_the_policy_sets_the_directory(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    cfg = load_pm_config(_policy(tmp_path, "paths:\n  runs: '{repo}/.state/journals'\n"), repo)
    assert cfg.resolved_runs_dir(repo) == repo / ".state" / "journals"


def test_pm_runs_dir_still_names_the_directory_itself(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    policy = _policy(tmp_path, f"paths:\n  runs: /elsewhere\npm:\n  runs_dir: {tmp_path / 'pm-runs'}\n")
    assert load_pm_config(policy, repo).resolved_runs_dir(repo) == tmp_path / "pm-runs"
