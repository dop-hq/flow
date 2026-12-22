"""paths.feedback, paths.evaluations and paths.expectations: the policy sets the evaluation places."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dopflow.cli import app
from dopflow.expectations import expectations_dir
from dopflow.feedback import feedback_path
from dopflow.journal import EventJournal, NodeStartedEvent, RunStartedEvent
from dopflow.paths import (
    resolve_all,
    resolve_evaluations_dir,
    resolve_expectations_dir,
    resolve_feedback_path,
)
from dopflow.schema import PathsSpec


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True, capture_output=True)
    return path.resolve()


def _policy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_are_todays_places() -> None:
    spec = PathsSpec()
    assert spec.feedback == "{repo}/docs/evaluations/feedback.jsonl"
    assert spec.evaluations == "{repo}/docs/evaluations"
    assert spec.expectations == "{checkout}/.dopflow/expectations"


def test_resolve_without_a_policy_names_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    assert resolve_feedback_path(repo, None) == repo / "docs" / "evaluations" / "feedback.jsonl"
    assert resolve_evaluations_dir(repo, None) == repo / "docs" / "evaluations"
    assert resolve_expectations_dir(repo, None) == repo / ".dopflow" / "expectations"
    assert expectations_dir(repo) == repo / ".dopflow" / "expectations"


def test_the_policy_sets_the_three_places(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    pol = _policy(
        tmp_path,
        "paths:\n  feedback: '{repo}/ev/fb.jsonl'\n  evaluations: /srv/ev\n  expectations: '{repo}/promises'\n",
    )
    assert resolve_feedback_path(repo, pol) == repo / "ev" / "fb.jsonl"
    assert resolve_evaluations_dir(repo, pol) == Path("/srv/ev")
    assert expectations_dir(repo, pol) == repo / "promises"
    assert set(resolve_all(repo, pol)) == {
        "runs",
        "worktrees",
        "feedback",
        "findings",
        "evaluations",
        "expectations",
        "audit",
        "audit_checks",
    }


def test_a_linked_worktree_names_the_main_checkouts_records_and_its_own_expectations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.delenv("DOP_FEEDBACK", raising=False)
    monkeypatch.delenv("DOP_FINDINGS", raising=False)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "--allow-empty", "-m", "i"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    lane = tmp_path / "lane"
    subprocess.run(["git", "worktree", "add", "-q", str(lane), "-b", "lane"], cwd=repo, check=True, capture_output=True)
    sub = lane / "nested" / "dir"
    sub.mkdir(parents=True)
    assert resolve_feedback_path(lane, None) == repo / "docs" / "evaluations" / "feedback.jsonl"
    assert resolve_evaluations_dir(lane, None) == repo / "docs" / "evaluations"
    assert resolve_expectations_dir(lane, None) == lane.resolve() / ".dopflow" / "expectations"
    assert resolve_expectations_dir(sub, None) == lane.resolve() / ".dopflow" / "expectations"

    # an explicit {repo} setting in the policy still resolves against the main checkout
    pol = _policy(tmp_path, "paths:\n  expectations: '{repo}/.dopflow/expectations'\n")
    assert resolve_expectations_dir(lane, pol) == repo / ".dopflow" / "expectations"

    # dop paths shows {checkout} resolved for the worktree and {repo} for runtime state and records
    res = CliRunner().invoke(app, ["paths", "--repo", str(sub), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["runs"] == str(repo / ".dopflow" / "runs")
    assert data["worktrees"] == str(repo / ".dopflow" / "worktrees")
    assert data["feedback"] == str(repo / "docs" / "evaluations" / "feedback.jsonl")
    assert data["findings"] == str(repo / ".dopflow" / "findings.jsonl")
    assert data["evaluations"] == str(repo / "docs" / "evaluations")
    assert data["expectations"] == str(lane.resolve() / ".dopflow" / "expectations")
    assert data["audit"] == str(repo / ".dopflow" / "audit")
    assert data["audit_checks"] == str(repo / ".dopflow" / "audit" / "checks")


def test_flag_and_env_win_over_the_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    pol = _policy(tmp_path, "paths:\n  feedback: '{repo}/ev/fb.jsonl'\n")
    monkeypatch.delenv("DOP_FEEDBACK", raising=False)
    assert feedback_path(None, repo=repo, policy_path=pol) == repo / "ev" / "fb.jsonl"
    monkeypatch.setenv("DOP_FEEDBACK", str(tmp_path / "env.jsonl"))
    assert feedback_path(None, repo=repo, policy_path=pol) == tmp_path / "env.jsonl"
    assert feedback_path(tmp_path / "flag.jsonl", repo=repo, policy_path=pol) == tmp_path / "flag.jsonl"


def test_dop_feedback_appends_to_the_policys_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    pol = _policy(tmp_path, "paths:\n  feedback: '{repo}/ev/fb.jsonl'\n")
    monkeypatch.delenv("DOP_FEEDBACK", raising=False)
    runs = tmp_path / "runs"
    run_id = "20261218T100000Z-aaaaaaaa"
    EventJournal(runs / run_id).append(RunStartedEvent(run_id=run_id, workflow="wf", entry="build", only_task="TASK-1"))
    EventJournal(runs / run_id).append(
        NodeStartedEvent(node_id="build", flow="build", step_id="build", node_type="agent", task_id="TASK-1", attempt=1)
    )
    res = CliRunner().invoke(
        app,
        ["feedback", "TASK-1", "--outcome", "ok", "--repo", str(repo), "--policy", str(pol), "--runs-dir", str(runs)],
    )
    assert res.exit_code == 0, res.output
    assert (repo / "ev" / "fb.jsonl").is_file()


def test_dop_paths_prints_the_resolved_places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "repo")
    pol = _policy(tmp_path, "paths:\n  evaluations: '{repo}/reports'\n")
    monkeypatch.delenv("DOP_FEEDBACK", raising=False)
    monkeypatch.delenv("DOP_FINDINGS", raising=False)
    res = CliRunner().invoke(app, ["paths", "--repo", str(repo), "--policy", str(pol), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data == {
        "runs": str(repo / ".dopflow" / "runs"),
        "worktrees": str(repo / ".dopflow" / "worktrees"),
        "feedback": str(repo / "docs" / "evaluations" / "feedback.jsonl"),
        "findings": str(repo / ".dopflow" / "findings.jsonl"),
        "evaluations": str(repo / "reports"),
        "expectations": str(repo / ".dopflow" / "expectations"),
        "audit": str(repo / ".dopflow" / "audit"),
        "audit_checks": str(repo / ".dopflow" / "audit" / "checks"),
    }
    text = CliRunner().invoke(app, ["paths", "--repo", str(repo), "--policy", str(pol)])
    assert f"evaluations: {repo / 'reports'}" in text.output


def test_dop_paths_rejects_an_unknown_placeholder(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    pol = _policy(tmp_path, "paths:\n  evaluations: '{home}/x'\n")
    res = CliRunner().invoke(app, ["paths", "--repo", str(repo), "--policy", str(pol)])
    assert res.exit_code == 1
