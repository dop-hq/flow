"""The `paths:` setting of the policy: runs and worktrees, `{repo}`, and where a repository's main checkout is."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from dopflow.paths import (
    main_checkout,
    read_paths,
    resolve_paths_runs,
    resolve_runs_dir,
    resolve_worktrees_dir,
)
from dopflow.schema import DEFAULT_RUNS, DEFAULT_WORKTREES, PathsSpec


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@e.x", "commit", "-q", "--allow-empty", "-m", "init")
    return path.resolve()


def _policy(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_sit_under_the_main_checkout() -> None:
    assert (DEFAULT_RUNS, DEFAULT_WORKTREES) == ("{repo}/.dopflow/runs", "{repo}/.dopflow/worktrees")
    spec = PathsSpec()
    assert (spec.runs, spec.worktrees) == (DEFAULT_RUNS, DEFAULT_WORKTREES)


def test_without_a_policy_the_defaults_apply(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    assert read_paths(None) == PathsSpec()
    assert resolve_runs_dir(repo, None) == repo / ".dopflow" / "runs"
    assert resolve_worktrees_dir(repo, None) == repo / ".dopflow" / "worktrees"


def test_a_policy_without_paths_keeps_the_defaults(tmp_path: Path) -> None:
    assert read_paths(_policy(tmp_path, "version: 1\n")) == PathsSpec()


def test_a_missing_policy_file_keeps_the_defaults(tmp_path: Path) -> None:
    assert read_paths(tmp_path / "absent.yaml") == PathsSpec()


def test_paths_set_both_directories_and_repo_names_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    policy = _policy(tmp_path, "paths:\n  runs: '{repo}/.state/runs'\n  worktrees: /srv/lanes\n")
    assert resolve_runs_dir(repo, policy) == repo / ".state" / "runs"
    assert resolve_worktrees_dir(repo, policy) == Path("/srv/lanes")


def test_a_linked_worktree_shares_the_main_checkouts_directories(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    assert main_checkout(linked) == repo
    assert resolve_runs_dir(linked, None) == repo / ".dopflow" / "runs"
    assert resolve_worktrees_dir(linked, None) == repo / ".dopflow" / "worktrees"


def test_checkout_placeholder_resolves_to_worktree_root_in_every_paths_key(tmp_path: Path) -> None:
    from dopflow.paths import checkout_root, resolve_all

    repo = _repo(tmp_path / "repo")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    sub = linked / "a" / "b"
    sub.mkdir(parents=True)
    assert checkout_root(linked) == linked.resolve()
    assert checkout_root(sub) == linked.resolve()
    policy = _policy(
        tmp_path,
        "paths:\n"
        "  runs: '{checkout}/r'\n"
        "  worktrees: '{checkout}/w'\n"
        "  feedback: '{checkout}/f.jsonl'\n"
        "  findings: '{checkout}/findings.jsonl'\n"
        "  evaluations: '{checkout}/ev'\n"
        "  expectations: '{checkout}/ex'\n"
        "  audit: '{checkout}/au'\n"
        "  audit_checks: '{checkout}/ac'\n",
    )
    resolved = resolve_all(sub, policy)
    assert resolved == {
        "runs": linked.resolve() / "r",
        "worktrees": linked.resolve() / "w",
        "feedback": linked.resolve() / "f.jsonl",
        "findings": linked.resolve() / "findings.jsonl",
        "evaluations": linked.resolve() / "ev",
        "expectations": linked.resolve() / "ex",
        "audit": linked.resolve() / "au",
        "audit_checks": linked.resolve() / "ac",
    }
    plain = tmp_path / "plain"
    plain.mkdir()
    assert checkout_root(plain) == plain.resolve()


def test_without_a_git_repository_repo_is_the_directory_dop_runs_from(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main_checkout(plain) == plain.resolve()
    assert resolve_runs_dir(plain, None) == plain.resolve() / ".dopflow" / "runs"


def test_a_relative_value_reads_from_the_directory_dop_runs_from(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    policy = _policy(tmp_path, "paths:\n  runs: journals\n")
    assert resolve_runs_dir(repo, policy) == repo / "journals"


def test_home_is_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _repo(tmp_path / "repo")
    policy = _policy(tmp_path, "paths:\n  runs: ~/dop/runs\n")
    assert resolve_runs_dir(repo, policy) == tmp_path / "home" / "dop" / "runs"


def test_an_unknown_placeholder_is_rejected(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    policy = _policy(tmp_path, "paths:\n  runs: '{branch}/runs'\n")
    with pytest.raises(ValueError, match=r"\{branch\}"):
        resolve_runs_dir(repo, policy)


def test_an_unknown_key_under_paths_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="run"):
        read_paths(_policy(tmp_path, "paths:\n  run: x\n"))


def test_other_policy_errors_do_not_stop_the_path_lookup(tmp_path: Path) -> None:
    """A command that reads only the runs directory does not validate accounts or routes."""
    policy = _policy(tmp_path, "accounts: {a: {harness: nope-not-a-dict}}\npaths:\n  runs: /r\n")
    assert read_paths(policy).runs == "/r"


def test_a_policy_that_is_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="mapping"):
        read_paths(_policy(tmp_path, "- a\n"))


def test_a_value_under_repo_reads_as_its_repo_relative_path() -> None:
    from dopflow.paths import runtime_suffixes

    assert runtime_suffixes(PathsSpec()) == {".dopflow/runs", ".dopflow/worktrees"}
    custom = PathsSpec(runs="{repo}/.state/runs", worktrees="/srv/lanes")
    assert runtime_suffixes(custom) == {".state/runs"}


def test_resolve_paths_runs_matches_resolve_runs_dir(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    assert resolve_paths_runs(PathsSpec(runs="{repo}/r"), repo) == repo / "r"


def test_the_policy_file_parses_with_the_whole_schema_too(tmp_path: Path) -> None:
    from dopflow.schema import load_policy

    policy = _policy(tmp_path, "version: 1\npaths:\n  runs: '{repo}/r'\n  worktrees: '{repo}/w'\n")
    assert yaml.safe_load(policy.read_text())["paths"]["runs"] == "{repo}/r"
    spec = load_policy(policy)
    assert spec.paths.runs == "{repo}/r"


def test_a_bare_layout_names_no_main_checkout_and_repo_falls_back_per_worktree(tmp_path: Path) -> None:
    """A common directory not called `.git` (a bare repository with worktrees) names no checkout."""
    main = _repo(tmp_path / "seed")
    bare = tmp_path / "proj" / ".bare"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(main), str(bare)], check=True, capture_output=True)
    linked = tmp_path / "proj" / "main"
    _git(bare, "worktree", "add", "-q", str(linked), "main")
    assert main_checkout(linked) == linked.resolve()
